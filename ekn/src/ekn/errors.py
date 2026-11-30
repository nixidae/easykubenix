"""The failure a library function of ekn raises for its caller to report."""

from __future__ import annotations


class EknError(RuntimeError):
    """A step cannot go on. The message is for the operator.

    `logged`: the function already wrote the message, with its details,
    through the log. `ekn`'s CLI then exits 1 and prints nothing more;
    otherwise it prints the message, as `SystemExit(message)` does.
    """

    def __init__(self, message: str, *, logged: bool = False) -> None:
        super().__init__(message)
        self.logged = logged

    def exit(self) -> SystemExit:
        """The `SystemExit` that ends `ekn` with this failure."""
        return SystemExit(1) if self.logged else SystemExit(str(self))
