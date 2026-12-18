"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.23"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "ffce4ba2ce2804e51c101e91b01c540974420a09fa00abaac9801d87cd4dbb6d"
INSTRUCTIONS_SHA256 = "8c2db959c2b70fb1247307d1350ff6e71a4d3e7a2c9475caaabb3607ab5e0f0c"
TRAINING_JUDGMENT_SHA256 = "aab4e04bdf574a918900ba7760ab7bd72be56f7c5a1a9154e98065c8ca5341b0"
