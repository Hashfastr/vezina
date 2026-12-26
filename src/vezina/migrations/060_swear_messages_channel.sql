-- a deleted thread's swear jar counts are taken back by its id
-- (vezina.swearjar.store.retract_channel): its messages get no delete events
CREATE INDEX swear_messages_channel ON swear_messages (channel_id);
