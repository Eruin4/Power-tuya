#!/usr/bin/env python3
"""Conservative Python AST and shell lexical checks; diagnostics never quote source."""
import argparse
import ast
import fnmatch
import io
import json
from pathlib import Path
import re
import sys
import tokenize

CONFIG = Path(__file__).with_name('antislop.json')


class Checker:
    def __init__(self, config):
        self.config = config
        self.findings = []
        self.seen = set()
        self.relative = {}

    def matches(self, key, value):
        return re.search(self.config[key], value)

    def emit(self, path, line, rule, ignored, kind=None):
        settings = self.config['rules'][rule]
        for entry in self.config.get('ignores', []):
            if (fnmatch.fnmatchcase(self.relative.get(str(path), path.name), entry['file'])
                    and line == entry['line'] and rule == entry['rule']
                    and entry.get('reason')):
                return
        if line in ignored or settings['severity'] == 'off':
            return
        identity = (str(path), line, rule, kind)
        if identity in self.seen:
            return
        self.seen.add(identity)
        self.findings.append({'file': str(path), 'line': line, 'rule': rule,
                              'severity': settings['severity'],
                              'message': kind if kind else settings['message']})

    def comments(self, path, comments, lines, ignored):
        for line, content, is_doc in comments:
            content = content.strip().lstrip('#').strip()
            if self.matches('license_pattern', content) or self.matches('ignore_pattern', content):
                continue
            for rule, settings in self.config['rules'].items():
                if 'pattern' in settings and re.search(settings['pattern'], content):
                    self.emit(path, line, rule, ignored)
            if not is_doc and re.search(self.config['comment_code_pattern'], content, re.X):
                self.emit(path, line, 'commented-code', ignored)
            words = re.findall(self.config['word_pattern'], content.lower())
            if not words or line >= len(lines):
                continue
            operation = lines[line].strip().lower()
            identifiers = set(re.findall(self.config['word_pattern'], operation))
            for verb, pattern in self.config['obvious_verbs'].items():
                if words[0] == verb and re.search(pattern, operation):
                    detail = set(words[1:]) - set(self.config['obvious_noise'])
                    if detail <= identifiers and len(words) <= self.config['obvious_max_words']:
                        self.emit(path, line, 'obvious-comment', ignored)

    def secret(self, path, line, name, value, ignored, dynamic=False):
        if (isinstance(value, str) and self.matches('secret_name_pattern', name)
                and len(value) >= self.config['secret_min_length']
                and not (dynamic and self.matches('secret_dynamic_pattern', value))):
            self.emit(path, line, 'hardcoded-secret', ignored, 'credential')

    @staticmethod
    def literal(node):
        try:
            return True, ast.literal_eval(node)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return False, None

    @staticmethod
    def name(node):
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return node.attr
        return ''

    @staticmethod
    def body(nodes):
        return [n for n in nodes if not (isinstance(n, ast.Expr)
                and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str))]

    def python(self, path, text, offset=0, inherited_ignores=()):
        lines = text.splitlines()
        comments = []
        ignored = set(inherited_ignores)
        try:
            for token in tokenize.generate_tokens(io.StringIO(text).readline):
                if token.type == tokenize.COMMENT:
                    comments.append((token.start[0], token.string, False))
                    if self.matches('ignore_pattern', token.string):
                        ignored.add(token.start[0] + offset)
            tree = ast.parse(text)
        except (SyntaxError, tokenize.TokenError, IndentationError):
            # A malformed source must not silently become a clean scan.
            self.emit(path, offset + 1, 'stub-body', ignored)
            return comments
        intentional_stubs = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                abstract = any(self.name(d) in self.config['abstract_decorators']
                               for d in node.decorator_list)
                interface = isinstance(node, ast.ClassDef) and any(
                    self.name(b) in self.config['interface_bases'] for b in node.bases)
                if abstract or interface:
                    intentional_stubs.update(range(node.lineno + offset, node.end_lineno + offset + 1))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = ast.get_docstring(node, clean=False)
                if doc is not None:
                    first = node.body[0]
                    comments.extend((first.lineno + n, value, True)
                                    for n, value in enumerate(doc.splitlines()))
        # Offset comment diagnostics for Python passed to shell's -c.
        shifted = [''] * offset + lines
        self.comments(path, [(n + offset, c, d) for n, c, d in comments], shifted, ignored)
        for node in ast.walk(tree):
            line = getattr(node, 'lineno', 1) + offset
            if line in ignored:
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body = self.body(node.body)
                if line in intentional_stubs:
                    pass
                elif not body or all(isinstance(n, ast.Pass) or (
                        isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)
                        and n.value.value is Ellipsis) for n in body):
                    self.emit(path, (body[0].lineno + offset) if body else line, 'stub-body', ignored)
                elif len(body) == 1 and isinstance(body[0], ast.Return):
                    valid, value = self.literal(body[0].value) if body[0].value else (True, None)
                    if valid and value in self.config['stub_literals']:
                        self.emit(path, body[0].lineno + offset, 'stub-body', ignored)
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if (line not in intentional_stubs and re.fullmatch(
                        self.config['rules']['stub-body']['pattern'], node.value.strip())):
                    self.emit(path, line, 'stub-body', ignored)
            if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                if line not in intentional_stubs and self.name(node.exc.func) == 'NotImplementedError':
                    self.emit(path, line, 'stub-body', ignored)
            if isinstance(node, ast.ExceptHandler):
                body = self.body(node.body)
                if not body or all(isinstance(n, ast.Pass) or (isinstance(n, ast.Expr)
                        and isinstance(n.value, ast.Constant) and n.value.value is Ellipsis) for n in body):
                    self.emit(path, line, 'empty-except', ignored)
                elif len(body) == 1 and isinstance(body[0], (ast.Return, ast.Assign, ast.AnnAssign)):
                    valid, value = self.literal(body[0].value) if body[0].value else (True, None)
                    if valid and value in self.config['fallback_literals']:
                        self.emit(path, line, 'silent-fallback', ignored)
                elif len(body) == 1:
                    terminal = body[0]
                    call = terminal.exc if isinstance(terminal, ast.Raise) else (
                        terminal.value if isinstance(terminal, ast.Expr) else None)
                    if (isinstance(call, ast.Call)
                            and self.name(call.func) in self.config['successful_exit_calls']
                            and call.args and isinstance(call.args[0], ast.Constant)
                            and call.args[0].value == 0):
                        self.emit(path, line, 'silent-fallback', ignored)
            if isinstance(node, (ast.With, ast.AsyncWith)):
                if any(isinstance(item.context_expr, ast.Call)
                       and self.name(item.context_expr.func) == 'suppress' for item in node.items):
                    self.emit(path, line, 'silent-fallback', ignored)
            if isinstance(node, ast.Call) and re.search(self.config['error_call_pattern'], self.name(node.func)):
                for argument in node.args[:1]:
                    if (isinstance(argument, ast.Constant) and isinstance(argument.value, str)
                            and argument.value.lower().strip().rstrip('.!') in self.config['generic_errors']):
                        self.emit(path, line, 'generic-error', ignored)
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                valid, value = self.literal(node.value)
                if valid:
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        name = self.name(target)
                        if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                            name = str(target.slice.value)
                        self.secret(path, line, name, value, ignored)
            if isinstance(node, ast.Dict):
                for key, value_node in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        valid, value = self.literal(value_node)
                        if valid:
                            self.secret(path, value_node.lineno + offset, key.value, value, ignored)
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    valid, value = self.literal(keyword.value)
                    if valid:
                        self.secret(path, keyword.value.lineno + offset, keyword.arg or '', value, ignored)
            if isinstance(node, (ast.If, ast.While)):
                valid, value = self.literal(node.test)
                if valid and not value:
                    self.emit(path, line, 'dead-code', ignored)
            for field in ('body', 'orelse', 'finalbody'):
                body = getattr(node, field, None)
                if isinstance(body, list):
                    for index, statement in enumerate(body[:-1]):
                        if isinstance(statement, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                            self.emit(path, body[index + 1].lineno + offset, 'dead-code', ignored)

        return comments

    @staticmethod
    def shell_tokens(text):
        """Track shell quotes across lines so hashes in strings are not comments."""
        comments, strings = [], []
        masked = list(text)
        index = 0
        while index < len(text):
            char = text[index]
            if char == '\\':
                index += 2
                continue
            if char == '#' and (index == 0 or text[index - 1].isspace() or text[index - 1] in ';|&'):
                end = text.find('\n', index)
                end = len(text) if end < 0 else end
                comments.append((text.count('\n', 0, index) + 1, text[index:end], False))
                masked[index:end] = ' ' * (end - index)
                index = end
            elif char in "'\"":
                start, quote = index, char
                index += 1
                while index < len(text):
                    if quote == '"' and text[index] == '\\':
                        index += 2
                        continue
                    if text[index] == quote:
                        break
                    index += 1
                end = min(index + 1, len(text))
                strings.append((start, text[start + 1:index]))
                masked[start:end] = ['\n' if c == '\n' else ' ' for c in text[start:end]]
                index = end
            else:
                index += 1
        return comments, strings, ''.join(masked)

    def shell(self, path, text):
        comments, strings, masked = self.shell_tokens(text)
        ignored = {n for n, c, _ in comments if self.matches('ignore_pattern', c)}
        self.comments(path, comments, text.splitlines(), ignored)
        for index, line in enumerate(masked.splitlines(), 1):
            if re.search(self.config['shell_fallback_pattern'], line):
                self.emit(path, index, 'silent-fallback', ignored)
            if re.search(self.config['shell_dead_pattern'], line):
                self.emit(path, index, 'dead-code', ignored)
        for match in re.finditer(self.config['shell_stub_pattern'], masked):
            self.emit(path, masked.count('\n', 0, match.start()) + 1, 'stub-body', ignored)
        for match in re.finditer(self.config['shell_after_terminator_pattern'], masked):
            self.emit(path, masked.count('\n', 0, match.start()) + 1, 'dead-code', ignored)
        for start, value in strings:
            prefix = text[:start].rsplit('\n', 1)[-1]
            if re.search(self.config['python_command_pattern'], prefix):
                self.python(path, value, text.count('\n', 0, start), ignored)
        masked_lines = masked.splitlines()
        for index, line in enumerate(text.splitlines(), 1):
            code = masked_lines[index - 1]
            for match in re.finditer(self.config['shell_fallback_pattern'], line):
                if code[match.start():match.start() + 1].strip():
                    self.emit(path, index, 'silent-fallback', ignored)
            for match in re.finditer(self.config['shell_error_pattern'], line):
                if code[match.start():match.start() + 1].strip():
                    self.emit(path, index, 'generic-error', ignored)
            for match in re.finditer(self.config['shell_secret_pattern'], line):
                self.secret(path, index, match[1], next(v for v in match.groups()[1:] if v is not None),
                            ignored, dynamic=match[3] is None)

    def scan(self, root):
        paths = [root] if root.is_file() else sorted(root.rglob('*'))
        for path in paths:
            if not path.is_file() or path.is_symlink():
                continue
            relative = path.name if root.is_file() else path.relative_to(root).as_posix()
            self.relative[str(path)] = relative
            if any(fnmatch.fnmatchcase(relative, p) for p in self.config['exclude']):
                continue
            try:
                text = path.read_text(encoding='utf-8')
            except UnicodeError:
                continue
            shell = text.startswith(('#!/bin/bash', '#!/bin/sh', '#!/usr/bin/env bash', '#!/usr/bin/env sh'))
            if not shell and not any(fnmatch.fnmatchcase(path.name, p) for p in self.config['include']):
                continue
            if self.matches('generated_pattern', '\n'.join(text.splitlines()[:5])):
                continue
            comments = []
            if path.suffix == '.py':
                comments = self.python(path, text)
            elif shell or path.suffix in ('.sh', '.bash'):
                self.shell(path, text)
                comments = self.shell_tokens(text)[0]
            else:
                comments = self.shell_tokens(text)[0] if '.env' in path.name else [
                    (n, l, False) for n, l in enumerate(text.splitlines(), 1)
                    if l.lstrip().startswith('#')]
                ignored = {n for n, c, _ in comments if self.matches('ignore_pattern', c)}
                self.comments(path, comments, text.splitlines(), ignored)
                for index, line in enumerate(text.splitlines(), 1):
                    for match in re.finditer(self.config['shell_secret_pattern'], line):
                        self.secret(path, index, match[1], next(v for v in match.groups()[1:] if v is not None),
                            ignored, dynamic=match[3] is None)
                    for match in re.finditer(self.config['data_secret_pattern'], line):
                        self.secret(path, index, match[1], match[2], ignored)
            ignored = {n for n, c, _ in comments if self.matches('ignore_pattern', c)}
            for kind, pattern in self.config['secret_signatures'].items():
                for match in re.finditer(pattern, text):
                    self.emit(path, text.count('\n', 0, match.start()) + 1,
                              'hardcoded-secret', ignored, kind)
        return sorted(self.findings, key=lambda f: (f['file'], f['line'], f['rule']))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    parser.add_argument('--config', type=Path, default=CONFIG)
    parser.add_argument('--json', action='store_true', help='Emit a JSON array')
    args = parser.parse_args(argv)
    if not args.path.exists():
        parser.error('scan path does not exist')
    try:
        config = json.loads(args.config.read_text())
        findings = Checker(config).scan(args.path)
    except (OSError, ValueError, KeyError, re.error):
        parser.error('cannot read sources or checker configuration')
    if args.json:
        print(json.dumps(findings, indent=2))
    else:
        for finding in findings:
            print('{file}:{line}:{rule}:{message}'.format(**finding))
    return int(any(f['severity'] == 'error' for f in findings))


if __name__ == '__main__':
    sys.exit(main())
