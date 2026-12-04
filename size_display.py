"""Size formatting shared by the download list and the details window."""


def format_bytes(size, estimated=False):
    if size is None:
        return "Unknown"
    value = size
    for unit in ("B", "KB", "MB", "GB", "TB", "PB", "EB"):
        if value < 1024 or unit == "EB":
            number = str(int(value)) if unit == "B" else f"{value:.2f}"
            return f"{'≈ ' if estimated else ''}{number} {unit}"
        value /= 1024
