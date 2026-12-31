"""gateway_back: the business routing layer between gateway-front and the rest
of the platform (docs/13). Owns agent_users, channel_bindings, sessions, usage,
the user-facing outbox, inbox, and reconcile; agent_core only ever sees
agent_user_id passed through by this service."""