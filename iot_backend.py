"""Private worker process. Only the API server invokes device operations here."""
import argparse
import json
import logging
from pathlib import Path
import sys

from iot_registry import TARGETS
from light_control import operate_ceiling
from tuya_control import DEFAULT_CONFIG, control, load_config

ACTIONS = ('status', 'on', 'off')
GROUPS = sorted({group for group, _ in TARGETS.values()})


def operate(config, target, action):
    group = TARGETS[target][0]
    try:
        item = load_config(config, group)
    except (OSError, ValueError, TypeError):
        return {'ok': False, 'error': 'configuration-invalid'}
    try:
        import tinytuya
        if group == 'ceiling-switch':
            result = operate_ceiling(item, target, action, tinytuya.OutletDevice)
        else:
            result = control(item, action, tinytuya.OutletDevice)
        return {**result, 'ok': True, 'target': target}
    except Exception:
        return {'ok': False, 'error': 'device-unavailable'}


def serve_group(config, group):
    for line in sys.stdin.buffer:
        request = json.loads(line)
        target, action = request['target'], request['action']
        if TARGETS[target][0] != group or action not in ACTIONS:
            return 2
        print(json.dumps(operate(config, target, action)), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    parser.add_argument('--serve-group', choices=GROUPS)
    parser.add_argument('target', choices=TARGETS, nargs='?')
    parser.add_argument('action', choices=ACTIONS, nargs='?')
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if args.serve_group is not None:
        if args.target is not None:
            parser.error('--serve-group takes no positional arguments')
        return serve_group(args.config, args.serve_group)
    if args.target is None or args.action is None:
        parser.error('target and action are required')
    result = operate(args.config, args.target, args.action)
    print(json.dumps(result))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
