def load():
    try:
        return read()
    except OSError:
        return {}
