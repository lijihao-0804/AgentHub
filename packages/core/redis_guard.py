"""Lua prefix for guarded operations. Pass the readiness key last; -1 denies."""

# A replicated or restored approval belongs to the original server process.
# Check on every grant, inside the same EVAL as the rolling window.
REDIS_PRIMARY_GUARD = r"""
local ready = redis.call('GET', KEYS[#KEYS])
if not ready or #ready ~= 40 then
    return -1
end
local info = redis.call('INFO', 'server', 'replication')
if info:match('\r\nrun_id:(%x+)\r\n') ~= ready
    or not info:find('\r\nrole:master\r\n', 1, true) then
    return -1
end
"""
