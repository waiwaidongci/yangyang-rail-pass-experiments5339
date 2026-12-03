"""Failures shared by the command line and HTTP transports."""

class ServiceError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code

    def response(self):
        return {"error": {"code": self.code, "message": str(self)}}
