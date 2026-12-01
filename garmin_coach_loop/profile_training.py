"""Release configuration for the independent Plugin coach."""

VERSION = "1.4.11"
HEALTH_DATA = False
OAUTH_SCOPES_ON = ("ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
OAUTH_SCOPES_OFF = ("ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE")
# This file owns packet selection; the packet owns its reviewed listing text.
SUBMISSION_PACKET = "chatgpt-app-submission.training.json"
TOOL_COUNT = 22
TOOL_CATALOGUE_SHA256 = "3e41305cae3e4e82bd7fd7abb8e496b011c67c95e9f3a50cd2ffdc00af0d5b36"
INSTRUCTIONS_SHA256 = "bc72b0624e983d97bbbd3682404545c482c44ce91bc5c44e3b42109f283d764c"
