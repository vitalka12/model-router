"""Exact offline cost arithmetic. No tariff persistence or execution permission."""
from fractions import Fraction
from decimal import Decimal, InvalidOperation
class UnknownTariffError(RuntimeError): pass

def calculate_cost(rates, tokens, multiplier='1'):
    if len(rates)!=5 or len(tokens)!=5: raise ValueError('five billing categories required')
    if any(r is None for r in rates): raise UnknownTariffError('unknown rate')
    for v in (*rates,*tokens):
        if type(v) is not int or not 0<=v<=2**63-1: raise ValueError('nonnegative integer required')
    return _rounded_cost(Fraction(sum(r*t for r,t in zip(rates,tokens)),1000), multiplier)


def _rounded_cost(total, multiplier):
    if not isinstance(multiplier,str) or len(multiplier)>64: raise ValueError('invalid multiplier')
    try: m=Decimal(multiplier)
    except InvalidOperation as e: raise ValueError('invalid multiplier') from e
    if not m.is_finite() or not 0<m<=1000000 or m.as_tuple().exponent < -12: raise ValueError('invalid multiplier')
    cost=total*Fraction(m)
    result=-(-cost.numerator//cost.denominator)
    if result>2**63-1: raise OverflowError('cost exceeds storage range')
    return result

def calculate_metered_cost(tariff, usage, multiplier='1'):
    """Price disjoint measured categories, each with an explicit quantity per rate."""
    if not isinstance(tariff, dict) or not tariff or not isinstance(usage, dict):
        raise ValueError('invalid tariff or usage')
    if set(tariff) != set(usage):
        raise UnknownTariffError('billing categories do not match')
    total = Fraction()
    for category, (rate, units_per_rate) in tariff.items():
        if not isinstance(category, str) or not category:
            raise ValueError('invalid billing category')
        quantity = usage[category]
        if rate is None or quantity is None:
            raise UnknownTariffError('unknown rate or quantity')
        for value in (rate, quantity):
            if type(value) is not int or not 0 <= value <= 2**63-1:
                raise ValueError('nonnegative integer required')
        if type(units_per_rate) is not int or not 1 <= units_per_rate <= 2**63-1:
            raise ValueError('positive rate unit required')
        total += Fraction(rate * quantity, units_per_rate)
    return _rounded_cost(total, multiplier)


def separate_inclusive_tokens(input_tokens, output_tokens, *, cache_read, cache_write, reasoning):
    """Split counters when the provider reports cached input and reasoning within totals."""
    for value in (input_tokens, output_tokens, cache_read, cache_write, reasoning):
        if type(value) is not int or not 0 <= value <= 2**63-1:
            raise ValueError('nonnegative token count required')
    ordinary_input = input_tokens - cache_read - cache_write
    ordinary_output = output_tokens - reasoning
    if ordinary_input < 0 or ordinary_output < 0:
        raise ValueError('token categories exceed inclusive totals')
    return {
        'input': ordinary_input, 'output': ordinary_output, 'cache_read': cache_read,
        'cache_write': cache_write, 'reasoning': reasoning,
    }
