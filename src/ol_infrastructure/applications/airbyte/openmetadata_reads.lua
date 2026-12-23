-- Let a caller make a fixed set of Airbyte reads without holding Airbyte's
-- admin credential.
--
-- Attached as a serverless-post-function in the `access` phase, so it runs after
-- key-auth (`rewrite`) and consumer-restriction (`access`, higher priority). Only
-- GETs of the public API paths below pass, with only the query arguments below.
-- The gateway trades the admin client credential for a token and sends it upstream
-- in place of any Authorization header the caller sent.
--
--   airbyte_server_url      where to request the token
--   airbyte_path_prefix     prefix the route is served under, dropped upstream
--   airbyte_client_id       admin client credential, merged in from a Secret
--   airbyte_client_secret
local core = require("apisix.core")
local http = require("resty.http")

local READS = "^/api/public/v1/(?:workspaces|connections|jobs"
    .. "|(?:sources|destinations)/[0-9a-fA-F-]{36})\\z"
local ARGUMENTS = {"limit", "offset", "workspaceIds", "connectionId"}
local TOKEN_PATH = "/api/public/v1/applications/token"
local TIMEOUT_MS = 10000
local EXPIRY_MARGIN_SECONDS = 30

-- One per worker. APISIX reloads this chunk when the plugin config changes, so
-- a new credential starts with no token.
local token, token_expires_at

local function admin_token(conf)
    if token and ngx.time() < token_expires_at then
        return token
    end

    local client = http.new()
    client:set_timeout(TIMEOUT_MS)
    local res, err = client:request_uri(conf.airbyte_server_url .. TOKEN_PATH, {
        method = "POST",
        headers = {["Content-Type"] = "application/json"},
        body = core.json.encode({
            client_id = conf.airbyte_client_id,
            client_secret = conf.airbyte_client_secret,
        }),
    })
    if not res then
        return nil, err
    end
    local body = res.status == 200 and core.json.decode(res.body)
    if type(body) ~= "table" or type(body.access_token) ~= "string" then
        return nil, "token request answered " .. res.status
    end

    token = body.access_token
    token_expires_at = ngx.time() + (tonumber(body.expires_in) or 0)
        - EXPIRY_MARGIN_SECONDS
    return token
end

return function(conf, ctx)
    if ngx.req.get_method() ~= "GET" then
        return 405, {message = "GET only"}
    end

    local prefix = conf.airbyte_path_prefix
    local path = ctx.var.uri:sub(#prefix + 1)
    if ctx.var.uri:sub(1, #prefix) ~= prefix or not ngx.re.find(path, READS, "jo") then
        return 403, {message = "this path is not open to the ingestion"}
    end

    local bearer, err = admin_token(conf)
    if not bearer then
        core.log.error("no Airbyte token for the OpenMetadata route: ", err)
        return 502, {message = "the gateway could not sign in to Airbyte"}
    end

    core.request.set_header(ctx, "Authorization", "Bearer " .. bearer)
    local sent, kept = ngx.req.get_uri_args(), {}
    for _, name in ipairs(ARGUMENTS) do
        kept[name] = sent[name]
    end
    local query = ngx.encode_args(kept)
    ctx.var.upstream_uri = path .. (query ~= "" and "?" .. query or "")
end
