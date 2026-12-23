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
-- This runs before openid-connect, on anonymous requests too, so the header says
-- only that the gateway handled the request. For it to vouch for X-Userinfo, no
-- client copy may be left when it is added. The identity-header-strip global
-- rule clears those already; clearing them here as well means a route that sends
-- the proof doesn't rely on that rule being deployed.
--
-- Both headers are cleared in every separator spelling: nginx passes underscores
-- through, and Django folds all of them onto one key.
local CLIENT_COPIES = {
    "X-Userinfo", "X_Userinfo",
    "X-Gateway-Secret", "X_Gateway-Secret",
    "X-Gateway_Secret", "X_Gateway_Secret",
}

return function(conf, ctx)
    local core = require("apisix.core")
    for i = 1, #CLIENT_COPIES do
        core.request.set_header(ctx, CLIENT_COPIES[i], nil)
    end

    local secret = conf.identity_proof_secret
    if type(secret) ~= "string" or secret == "" then
        -- Without the header the application refuses the login, so say why here.
        core.log.error("no identity_proof_secret on the plugin config: does ",
                       "its Secret have that key? host=", ctx.var.host)
        return
    end
    core.request.set_header(ctx, "X-Gateway-Secret", secret)
end
