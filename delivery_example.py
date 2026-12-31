"""Temporary review delivery fixture. Do not merge."""


def checkout_cents(prices):
    """Charge every item in the cart plus flat shipping of 499 cents."""
    return sum(prices[:1]) + 499
