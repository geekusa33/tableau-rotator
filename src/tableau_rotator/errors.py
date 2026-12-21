"""Exception types. Every message is safe to print: none carries a secret value."""


class RotatorError(Exception):
    """Base class. ``exit_code`` is what the CLI returns for this failure."""

    exit_code = 1


class ConfigError(RotatorError):
    exit_code = 2


class LockHeldError(RotatorError):
    exit_code = 3


class UnsafeStateError(RotatorError):
    """The journal shows an operation that has to be finished or confirmed first."""

    exit_code = 4


class RotationError(RotatorError):
    exit_code = 5


class RotationTimeoutError(RotationError):
    exit_code = 6


class StaleVersionError(RotationError):
    exit_code = 7


class UnchangedValueError(RotationError):
    exit_code = 8


class DestinationError(RotatorError):
    exit_code = 9


class WrongDestinationError(DestinationError):
    exit_code = 10


class PartialDeliveryError(DestinationError):
    exit_code = 11


class VerificationError(DestinationError):
    exit_code = 12
