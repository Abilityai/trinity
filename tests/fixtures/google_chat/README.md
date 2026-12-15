# Google Chat event fixtures

Chat event payloads as Google Chat delivers them to a Chat app's Cloud Pub/Sub
topic, used by `tests/unit/test_google_chat_*.py`. Every name, id and email is
synthetic (`example.com`); the shapes follow the public Chat API interaction
event format, the Workspace add-on envelope (`chat.messagePayload`) and the
Workspace Events API `google.workspace.chat.message.v1.created` payload. Tests
wrap each file in a Pub/Sub `ReceivedMessage` (base64 `data`) themselves, so
the bytes on the wire are exercised too.
