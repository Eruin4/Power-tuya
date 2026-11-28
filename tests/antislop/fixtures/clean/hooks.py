# Copyright 2026 Example. All rights reserved.
# SPDX-License-Identifier: MIT
from abc import ABC, abstractmethod
from typing import Protocol


class Reader(ABC):
    @abstractmethod
    def read(self):
        pass


class Writer(Protocol):
    def write(self, data):
        ...


class InputError(Exception):
    pass


def close():
    pass  # antislop: ignore -- interface hook has no owned resources


message = '# TODO: this is a string, not a comment'
# The reply may be lost after the device applies the operation.
result = read_again()
