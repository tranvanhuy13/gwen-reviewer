"""Optional shared circuit breaker for review models, using Redis REST."""

import hashlib
import math
import os
import time
import uuid

import requests


# Redis time avoids clock skew between serverless instances. A persistent marker
# survives cooldown expiry so only one request can attempt recovery.
ACQUIRE = """
local now = tonumber(redis.call('TIME')[1])
if redis.call('EXISTS', KEYS[1]) == 0 then return 1 end
local until_at = tonumber(redis.call('HGET', KEYS[1], 'until') or '0')
local lease = tonumber(redis.call('HGET', KEYS[1], 'lease') or '0')
if until_at > now or lease > now then return 0 end
redis.call('HSET', KEYS[1], 'owner', ARGV[1], 'lease', now + tonumber(ARGV[2]))
return 2
"""
FINISH = """
local owner = redis.call('HGET', KEYS[1], 'owner')
if ARGV[1] ~= '' and owner ~= ARGV[1] then return 0 end
if ARGV[1] == '' and owner and owner ~= '' then return 0 end
if ARGV[2] == 'success' then
  if ARGV[1] ~= '' then redis.call('DEL', KEYS[1]) end
elseif ARGV[2] == 'release' then
  if ARGV[1] ~= '' then redis.call('HDEL', KEYS[1], 'owner', 'lease') end
else
  local now = tonumber(redis.call('TIME')[1])
  local previous = tonumber(redis.call('HGET', KEYS[1], 'until') or '0')
  local base_seconds = tonumber(ARGV[3])
  local streak = tonumber(redis.call('HGET', KEYS[1], 'streak') or '0') + 1
  if ARGV[2] == 'timeout' and streak >= 2 and base_seconds < 300 then
    base_seconds = 300
  end
  redis.call('HSET', KEYS[1], 'until', math.max(previous, now + base_seconds), 'streak', streak)
  redis.call('HDEL', KEYS[1], 'owner', 'lease')
  redis.call('EXPIRE', KEYS[1], 172800)
end
return 1
"""


class ModelState:
    def __init__(self, api_key: str, deadline: float, *, namespace: str | None = None):
        self.url = os.getenv('UPSTASH_REDIS_REST_URL', '').rstrip('/')
        self.token = os.getenv('UPSTASH_REDIS_REST_TOKEN', '')
        resolved_namespace = namespace or os.getenv('REVIEW_MODEL_STATE_NAMESPACE', 'gwen-review')
        resolved_namespace += ':' + os.getenv('VERCEL_ENV', 'local')
        # Never persist credentials; separate deployments/projects via namespace.
        scope = hashlib.sha256(api_key.encode()).hexdigest()[:24]
        self.prefix = f'{resolved_namespace}:{scope}:'
        self.deadline = deadline
        self.owners: dict[str, str] = {}
        self.enabled = self.url.startswith('https://') and bool(self.token)

    def command(self, script: str, model: str, *args: str):
        if not self.enabled:
            return None
        remaining = self.deadline - time.monotonic()
        if remaining < 3:
            return None
        try:
            response = requests.post(
                self.url, json=['EVAL', script, 1, self.prefix + model, *args],
                headers={'Authorization': f'Bearer {self.token}'}, timeout=(1, 1),
                allow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get('error') or type(payload.get('result')) is not int:
                raise ValueError('Invalid state response')
            return payload['result']
        except (requests.RequestException, ValueError, TypeError, AttributeError):
            # Avoid repeated storage timeouts during this review; never log secrets.
            print('[WARN] Model state unavailable; using normal review fallback.')
            self.enabled = False
            return None

    def acquire(self, model: str) -> bool:
        owner = uuid.uuid4().hex
        lease_seconds = max(135, math.ceil(self.deadline - time.monotonic()) + 15)
        result = self.command(ACQUIRE, model, owner, str(lease_seconds))
        if result == 2:
            self.owners[model] = owner
        return result != 0

    def finish(self, model: str, action: str, seconds: int = 0):
        self.command(FINISH, model, self.owners.pop(model, ''), action, str(seconds))

    def failure(self, model: str, reason: str):
        # Daily quota has no reliable reset timestamp in the current error parser.
        seconds = {'overloaded': 300, 'timeout': 120, 'daily_quota': 3600}.get(reason)
        action = reason if seconds else 'release'
        self.finish(model, action, seconds or 0)

    def success(self, model: str):
        self.finish(model, 'success')

    def release(self, model: str):
        self.finish(model, 'release')
