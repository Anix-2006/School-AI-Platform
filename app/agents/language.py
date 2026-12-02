LANGUAGE_NAMES = {"en": "English", "hi": "Hindi", "te": "Telugu"}


def language_name(code: str | None) -> str:
    """Agents get the language name, not the code - models don't reliably
    treat 'te' as Telugu."""
    code = (code or "en").strip()
    return LANGUAGE_NAMES.get(code.lower(), code)


def reply_in_language_rule(code: str | None) -> str:
    """Hard rule so the model does not mirror the parent's typed language."""
    name = language_name(code)
    return (
        f"Always write the entire reply in {name}. "
        f"Even if the parent wrote in English or another language, reply only in {name}."
    )
