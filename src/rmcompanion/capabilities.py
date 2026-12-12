from rmcompanion.converter.office import office_available

CAPABILITIES: list[str] = ["search", "tasks", "highlights", "converter"]
if office_available():
    CAPABILITIES.append("office")
