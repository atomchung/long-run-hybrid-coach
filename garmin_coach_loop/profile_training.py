"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.11"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "35957424c245586c10158caa2e460af9c873b2e890a4c74bd1ed553c15dca6e3"
INSTRUCTIONS_SHA256 = "79c63f531db551e84036287489f11f8b207c5c6c2d5941055ca23cc3cbc5dad0"
