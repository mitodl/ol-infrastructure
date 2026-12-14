// Which origin a request goes to, and the object key a static request maps to.
//
// Two legs are not covered, because falco cannot reach them. The WebSocket
// handoff: falco protects the Upgrade header and does not know return(upgrade).
// vcl_recv after a restart: req.restarts is always 0 here and cannot be injected.

// @scope: recv
// @suite: a hashed JupyterLab bundle maps to its bucket key
sub test_lab_bundle_key {
  set req.http.Fastly-SSL = "1";
  set req.url = "/user/0f3a9c1e/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "LOOKUP");
  assert.equal(req.backend, F_static_bucket);
  assert.equal(req.url, "/static/lab/4105.5144c29f0bbce103fec4.js");
  assert.equal(req.http.Nb-Original-Url, "/user/0f3a9c1e/static/lab/4105.5144c29f0bbce103fec4.js");
  assert.equal(req.http.Nb-Origin, "bucket");
}

// @scope: recv
// @suite: another learner asking with ?v= gets the same key
sub test_key_is_shared_between_learners {
  set req.http.Fastly-SSL = "1";
  set req.url = "/user/77b2d4aa/static/lab/4105.5144c29f0bbce103fec4.js?v=5144c29f0bbce103fec4";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "LOOKUP");
  assert.equal(req.url, "/static/lab/4105.5144c29f0bbce103fec4.js");
}

// @scope: recv
// @suite: Notebook bundles, extension bundles and bare hashed names map to keys
sub test_other_published_paths {
  set req.http.Fastly-SSL = "1";
  set req.url = "/user/u1/static/notebook/notebook_core.b4f6d2e7a1c3905f8e21.js?v=b4f6d2e7a1c3905f8e21";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/static/notebook/notebook_core.b4f6d2e7a1c3905f8e21.js");
  assert.equal(req.backend, F_static_bucket);

  set req.url = "/user/u1/lab/extensions/@jupyter-widgets/jupyterlab-manager/static/835.0a1b2c3d4e5f6a7b8c9d.js?v=0a1b2c3d4e5f6a7b8c9d";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/lab/extensions/@jupyter-widgets/jupyterlab-manager/static/835.0a1b2c3d4e5f6a7b8c9d.js");
  assert.equal(req.backend, F_static_bucket);

  set req.url = "/user/u1/static/notebook/1cb1c39ea642f26a4dfe.woff";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/static/notebook/1cb1c39ea642f26a4dfe.woff");

  // 16 characters from JupyterLab 4.6 and Notebook 7.6
  set req.url = "/user/u1/static/lab/main.0123456789abcdef.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.url, "/static/lab/main.0123456789abcdef.js");
}

// @scope: recv
// @suite: HEAD is looked up like GET
sub test_head_is_static {
  set req.http.Fastly-SSL = "1";
  set req.method = "HEAD";
  set req.url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "LOOKUP");
  assert.equal(req.backend, F_static_bucket);
}

// @scope: recv
// @suite: files the build never publishes go to the pod, URL untouched
sub test_unpublished_static_passes {
  set req.http.Fastly-SSL = "1";

  set req.url = "/user/u1/static/favicons/favicon-busy-1.ico";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);
  assert.equal(req.url, "/user/u1/static/favicons/favicon-busy-1.ico");
  assert.equal(req.http.Nb-Origin, "apisix");
  assert.is_notset(req.http.Nb-Original-Url);

  // no hash in the name
  set req.url = "/user/u1/static/lab/index.html";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);

  // jupyter_server/static: the hash is only in ?v=
  set req.url = "/user/u1/static/style/bootstrap.min.css?v=0123456789abcdef0123456789abcdef";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);

  // 15 hex characters is not a content hash
  set req.url = "/user/u1/static/lab/main.0123456789abcde.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);

  set req.url = "/user/u1/lab/extensions/jupyterlab_pygments/package.json";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);
}

// @scope: recv
// @suite: everything that is not under /user/<name>/ passes to APISIX
sub test_non_static_passes {
  set req.http.Fastly-SSL = "1";

  set req.url = "/hub/static/js/home.js?v=20240101";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);

  set req.url = "/user/u1/api/contents/notebook.ipynb";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);

  // no /user/<name> prefix: this is not a URL Jupyter serves
  set req.url = "/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);

  // the name is one path segment
  set req.url = "/user/u1/extra/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);
}

// @scope: recv
// @suite: a write to a static path passes to APISIX
sub test_post_passes {
  set req.http.Fastly-SSL = "1";
  set req.method = "POST";
  set req.url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.backend, F_apisix);
  assert.equal(req.url, "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js");
}

// @scope: recv
// @suite: a client cannot supply the fallback URL
sub test_client_fallback_header_is_dropped {
  set req.http.Fastly-SSL = "1";
  set req.http.Nb-Original-Url = "/user/victim/api/contents";
  set req.url = "/hub/home";
  testing.call_subroutine("vcl_recv");
  assert.equal(testing.state, "PASS");
  assert.equal(req.url, "/hub/home");
  assert.is_notset(req.http.Nb-Original-Url);
  assert.equal(req.http.Nb-Origin, "apisix");
}

// @scope: recv
// @suite: plain HTTP is redirected before anything else
sub test_plain_http_is_refused {
  set req.url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.error(801);
}

// @scope: recv
// @suite: a purge has to carry a Fastly API token
sub test_purge_requires_auth {
  set req.http.Fastly-SSL = "1";
  set req.method = "FASTLYPURGE";
  set req.url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.equal(req.http.Fastly-Purge-Requires-Auth, "1");
  assert.equal(req.url, "/static/lab/4105.5144c29f0bbce103fec4.js");

  unset req.http.Fastly-Purge-Requires-Auth;
  set req.method = "GET";
  set req.url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_recv");
  assert.is_notset(req.http.Fastly-Purge-Requires-Auth);
}
