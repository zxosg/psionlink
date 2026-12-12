class PsionError(Exception):
    """An actionable connection, protocol, device, or validation failure."""


class ProtocolError(PsionError):
    pass


class DeviceError(PsionError):
    def __init__(self, code: int, operation: str):
        self.code = code
        names = {
            -1: "not found", -5: "not supported", -6: "invalid argument",
            -8: "bad handle", -11: "already exists", -12: "path not found",
            -14: "in use", -18: "not ready", -20: "corrupt",
            -21: "access denied", -22: "locked", -23: "write failed",
            -25: "end of file", -26: "disk full", -28: "bad name",
            -33: "timeout", -36: "disconnected",
        }
        super().__init__(f"{operation}: EPOC error {code} ({names.get(code, 'device failure')})")
