"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.11"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "51e62a1d46012ac6464a9d8395bf4939a56b1f469b744c20fc8ddf27e76b8de7"
INSTRUCTIONS_SHA256 = "36c8427d5a1ab0363fd72851d425f73764d6535c9d0e70eb5dc2f3df88830856"
