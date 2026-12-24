class DomainError(Exception):

    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = (status, code, message)
        self.retry_after = None
        super().__init__(message)

def require(condition, message='Operation is not permitted in the current state.', status=409, code='CONFLICT'):
    if not condition:
        raise DomainError(status, code, message)
