-- Run one of a fixed list of GraphQL queries, chosen by name.
--
-- Attached as a serverless-pre-function in the `access` phase, after key-auth
-- and consumer-restriction have run in `rewrite`. The caller sends
-- {"operationName": ..., "variables": {...}} and never the query itself: the
-- text comes from `persisted_queries` on the plugin config, and the body that
-- reaches the upstream is built here. Nothing else the caller sent can select an
-- operation, including the query string and the content type, both of which
-- Dagster's webserver also reads GraphQL from.
--
--   persisted_queries                  operation name -> query text
--   persisted_queries_max_body_bytes   largest request body to read
return function(conf, ctx)
    local core = require("apisix.core")

    if ngx.req.get_method() ~= "POST" then
        return 405, {message = "POST only"}
    end

    local raw = core.request.get_body(conf.persisted_queries_max_body_bytes, ctx)
    local payload = raw and core.json.decode(raw)
    if type(payload) ~= "table" then
        return 400, {message = "the body must be a JSON object"}
    end

    local name = payload.operationName
    local query = type(name) == "string" and conf.persisted_queries[name]
    if not query then
        return 403, {message = "operationName is not a persisted query"}
    end

    local variables = payload.variables
    if variables ~= nil and type(variables) ~= "table" then
        return 400, {message = "variables must be a JSON object"}
    end

    ngx.req.set_header("Content-Type", "application/json")
    ngx.req.set_body_data(core.json.encode({query = query, variables = variables}))
    ctx.var.upstream_uri = "/graphql"
end
