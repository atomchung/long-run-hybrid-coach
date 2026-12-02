"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.12"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "2f7d3786a144f158525e088a98648f91c8928f71c3dfad9c3f4222017f53b953"
INSTRUCTIONS_SHA256 = "8189eb9de8c48894cb7cf0ac506b6eef91174a794a49e185ade6116cc905a22d"
