-- Send the application the secret that proves a request came through the gateway.
--
-- mitol-apigateway ignores X-Userinfo on a request without it, once the
-- application lists the same secret in MITOL_APIGATEWAY_PROOF_SECRETS. Until
-- then the header is ignored.
--
-- The secret arrives as `identity_proof_secret` on the plugin config, merged in
-- by the ingress controller from the Secret the plugin's secretRef names. It is
-- never written into the ApisixRoute, which anything allowed to read routes
-- could then read.
--
-- This runs before openid-connect, so the header says only that the gateway
-- handled the request. That is enough: the identity-header-strip global rule
-- has already cleared any X-Userinfo the client sent, so one that reaches the
-- application alongside this header was set by the gateway.
return function(conf, ctx)
    local core = require("apisix.core")
    local secret = conf.identity_proof_secret
    if type(secret) ~= "string" or secret == "" then
        -- Without the header the application refuses the login, so say why here.
        core.log.error("no identity_proof_secret on the plugin config: does ",
                       "its Secret have that key? host=", ctx.var.host)
        secret = nil
    end
    -- Overwrites a client's copy, or clears it when there is no secret to send.
    core.request.set_header(ctx, "X-Gateway-Secret", secret)
end
