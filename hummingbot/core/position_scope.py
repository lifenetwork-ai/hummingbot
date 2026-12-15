"""Position identity shared by managed configuration, recording and recovery."""


def position_key(connector, pair, side):
    """Spot changes direction within one net hold. Hedge legs have separate histories."""
    return connector, pair, 'NET' if connector == 'okx' else side


def checked_position_key(connector, pair, side, amount, *, initial=False):
    if (side not in ('BUY', 'SELL') or not amount.is_finite() or amount < 0 or (initial and not amount)):
        raise ValueError('Invalid position direction or quantity')
    return position_key(connector, pair, side)


def managed_position_key(connector, pair, side, amount, *, initial=False):
    if (connector not in ('okx', 'okx_perpetual') or not isinstance(pair, str)
            or not pair.endswith('-USDT') or not pair[:-5]):
        raise ValueError('Invalid managed position')
    return checked_position_key(connector, pair, side, amount, initial=initial)


def validate_initial_positions(config, positions):
    """Reject ambiguous seeds before pricing them. Only stored legs may be flat."""
    seen = set()
    for position in positions:
        key = managed_position_key(position.connector_name, position.trading_pair,
                                   position.side.name, position.amount, initial=True)
        if (key in seen or getattr(config, 'connector_name', key[0]) != key[0]
                or getattr(config, 'trading_pair', key[1]) != key[1]):
            raise ValueError('Duplicate or out-of-scope initial position')
        seen.add(key)
