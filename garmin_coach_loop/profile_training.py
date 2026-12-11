"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.21"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "3384c476f7186cfed2371bb65d5e95fa2b4a2469f4eac8ce1c9d9627357d74db"
INSTRUCTIONS_SHA256 = "8d6e9bc73d8439035211b76016563e3aa1df5e9ea674e0ff04a7db0c4cffe742"
TRAINING_JUDGMENT_SHA256 = "aab4e04bdf574a918900ba7760ab7bd72be56f7c5a1a9154e98065c8ca5341b0"
