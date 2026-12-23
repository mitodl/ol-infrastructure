-- Log who made each non-read request on a route that logs in through the gateway.
--
-- For an application that signs everyone in as one shared account, the gateway is
-- the only place that knows the person. openid-connect clears any X-Userinfo the
-- client sent and then sets its own, so the header is trusted only on a request
-- that got past it, which is one that has an upstream_status.
--
-- Runs in the log phase. The line goes to the error log at warn, the lowest level
-- the gateway keeps, and nginx adds the request_id that the access log also has.
return function(conf, ctx)
    local method = ctx.var.request_method
    if method == "GET" or method == "HEAD" or method == "OPTIONS" then
        return
    end
    local status = ctx.var.upstream_status
    if not status or status == "" or status == "-" then
        return
    end
    local core = require("apisix.core")
    local header = core.request.header(ctx, "X-Userinfo")
    local decoded = header and ngx.decode_base64(header)
    local user = decoded and core.json.decode(decoded)
    if type(user) ~= "table" then
        user = {}
    end
    -- JSON, so that no value can start a new log line or add a field.
    core.log.warn("gateway_actor ", core.json.encode({
        user = user.preferred_username or user.email or "unknown",
        sub = user.sub,
        host = ctx.var.host,
        method = method,
        path = ctx.var.uri,
        status = status,
    }))
end
