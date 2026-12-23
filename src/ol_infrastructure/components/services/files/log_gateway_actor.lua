-- Log who made each non-read request on a route that logs in through the gateway.
--
-- For an application that signs everyone in as one shared account, the gateway is
-- the only place that knows the person. openid-connect clears any X-Userinfo the
-- client sent and then sets its own, so the header can be trusted once it has run.
--
-- Runs in the access phase: openid-connect has let the request through in rewrite, a
-- client that disconnects early can't prevent the line, and a body that nginx wrote
-- to disk can still be read. before_proxy won't do, because APISIX runs it again for
-- an upstream retry, where reading the body raises an error and the user gets a 500.
-- There is no status yet; the access log has it under the same request_id.
--
-- The body names the object, but can also hold credentials, so only top-level
-- "...Id" fields with a UUID value are logged. nginx cuts an error log line at
-- 4096 bytes, so the ids are bounded and the path, which may be cut, comes last.
-- The line is logged at warn, the lowest level the gateway keeps.
local MAX_BODY_BYTES = 8 * 1024 * 1024
local MAX_PATH_BYTES = 512
local MAX_IDS = 24
local MAX_KEY_BYTES = 40
local UUID = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"

local function text(value)
    if type(value) == "string" and value ~= "" then
        return value
    end
end

return function(conf, ctx)
    local var = ctx.var
    local method = var.request_method
    if method == "GET" or method == "HEAD" or method == "OPTIONS" then
        return
    end
    local core = require("apisix.core")

    -- 0 lifts the 100-header limit of core.request.header. openid-connect adds its
    -- header last, so a client could push it past the limit with padding. Not
    -- $http_x_userinfo either: nginx also fills that from a client's X_Userinfo.
    local header = text(ngx.req.get_headers(0)["X-Userinfo"])
    local decoded = header and ngx.decode_base64(header)
    local user = decoded and core.json.decode(decoded)
    if type(user) ~= "table" then
        user = {}
    end

    local ids = {}
    local ids_note = ""
    local raw, err = core.request.get_body(MAX_BODY_BYTES, ctx)
    if err then
        ids_note = "body not read"
    end
    local body = raw and core.json.decode(raw)
    if type(body) == "table" then
        for key, value in pairs(body) do
            if type(key) == "string" and #key <= MAX_KEY_BYTES
                    and key:find("^%a+Id$") and type(value) == "string"
                    and value:find(UUID) then
                ids[#ids + 1] = key .. "=" .. value
            end
        end
        table.sort(ids)
        if #ids > MAX_IDS then
            ids_note = (#ids - MAX_IDS) .. " more not shown"
        end
    end

    -- Encoded one by one to fix the order, which a table would not. JSON strings,
    -- so that no value can start a new log line or add a field.
    local fields = {
        {"user", text(user.preferred_username) or text(user.email) or "unknown"},
        {"sub", text(user.sub) or ""},
        {"request_id", var.request_id or ""},
        {"host", var.host or ""},
        {"method", method},
        {"ids_note", ids_note},
        {"ids", table.concat(ids, " ", 1, math.min(#ids, MAX_IDS))},
        {"path", (var.uri or ""):sub(1, MAX_PATH_BYTES)},
    }
    for i, field in ipairs(fields) do
        fields[i] = '"' .. field[1] .. '":' .. core.json.encode(field[2])
    end
    core.log.warn("gateway_actor {", table.concat(fields, ","), "}")
end
