def format_size(n: int) -> str:
    """Размер в кратком формате для терминала."""
    size = float(max(0, n or 0))
    for unit in ("Б", "КБ", "МБ"):
        if size < 1024:
            return f"{int(size)} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} ГБ"
