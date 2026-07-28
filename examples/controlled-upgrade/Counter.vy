value: uint256


@external
def increment(amount: uint256):
    self.value += amount


@external
@view
def current() -> uint256:
    return self.value
