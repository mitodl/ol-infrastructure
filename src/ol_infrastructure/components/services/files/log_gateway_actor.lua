-- Log who made each non-read request on a route that logs in through the gateway.
--
-- For an application that signs everyone in as one shared account, the gateway is
-- the only place that knows the person. openid-connect clears any X-Userinfo the
-- client sent and then sets its own, so the header is trusted only on a request
-- that got past it, which is one that has an upstream_addr. upstream_status is no
-- use for that: it is empty when the client disconnects first, and the application
-- still makes the change.
--
-- The body names the object, but can also hold credentials, so only top-level
-- "...Id" fields with a UUID value are logged. nginx cuts an error log line at
-- 4096 bytes, so the user comes first and the path and the ids are bounded.
--
-- Runs in the log phase. The line goes to the error log at warn, the lowest level
-- the gateway keeps.
local MAX_PATH_BYTES = 512
local MAX_IDS = 8
local UUID = "^%x%x%x%x%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%-%x%x%x%x%x%x%x%x%x%x%x%x$"

return function(conf, ctx)
    local var = ctx.var
    local method = var.request_method
    if method == "GET" or method == "HEAD" or method == "OPTIONS" then
        return
    end
    if (var.upstream_addr or "") == "" then
        return
    end
    local core = require("apisix.core")

    local header = core.request.header(ctx, "X-Userinfo")
    local decoded = header and ngx.decode_base64(header)
    local user = decoded and core.json.decode(decoded)
    if type(user) ~= "table" then
        user = {}
    end

    local ids = {}
    local body = var.request_body and core.json.decode(var.request_body)
    if type(body) == "table" then
        for key, value in pairs(body) do
            if #ids < MAX_IDS and type(key) == "string" and #key <= 64
                    and key:find("Id$") and type(value) == "string"
                    and value:find(UUID) then
                ids[#ids + 1] = key .. "=" .. value
            end
        end
        table.sort(ids)
    end

    -- Encoded one by one to fix the order, which a table would not. JSON strings,
    -- so that no value can start a new log line or add a field.
    local fields = {
        {"user", user.preferred_username or user.email or "unknown"},
        {"sub", user.sub or ""},
        {"request_id", var.request_id or ""},
        {"host", var.host or ""},
        {"method", method},
        {"status", var.status or ""},
        {"ids", table.concat(ids, " ")},
        {"path", (var.uri or ""):sub(1, MAX_PATH_BYTES)},
    }
    for i, field in ipairs(fields) do
        fields[i] = '"' .. field[1] .. '":' .. core.json.encode(tostring(field[2]))
    end
    core.log.warn("gateway_actor {", table.concat(fields, ","), "}")
end
