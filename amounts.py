"""Amounts of money as text. Used by the order flow and the campaign names."""

DEFAULT_CURRENCY = "EUR"


def money(menu: dict, amount: float, lang: str = "de") -> str:
    """
    Format an amount for customers. EUR follows local habits: German and
    Turkish write "7,50 €", English writes "€7.50". Other currencies fall back
    to "7.50 XYZ".
    """
    currency = menu.get("currency", DEFAULT_CURRENCY)
    if currency == "EUR":
        if lang == "en":
            return f"€{amount:.2f}"
        return f"{amount:.2f}".replace(".", ",") + " €"
    return f"{amount:.2f} {currency}"
