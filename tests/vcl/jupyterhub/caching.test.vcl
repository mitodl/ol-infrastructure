// What is stored, and what happens when the bucket cannot answer. Nothing a
// pod returns may be cached, whatever headers it sends.

// @scope: miss
// @suite: the bucket never sees the learner's cookies
sub test_bucket_request_has_no_cookie {
  set req.backend = F_static_bucket;
  set bereq.http.Cookie = "jupyterhub-session-id=abc";
  set bereq.http.Nb-Origin = "bucket";
  set bereq.http.Nb-Original-Url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  testing.call_subroutine("vcl_miss");
  assert.is_notset(bereq.http.Cookie);
  assert.is_notset(bereq.http.Nb-Origin);
  assert.is_notset(bereq.http.Nb-Original-Url);
}

// @scope: pass
// @suite: APISIX keeps the cookies and loses the internal headers
sub test_apisix_request_keeps_cookie {
  set req.backend = F_apisix;
  set bereq.http.Cookie = "jupyterhub-session-id=abc";
  set bereq.http.Nb-Origin = "apisix";
  testing.call_subroutine("vcl_pass");
  assert.equal(bereq.http.Cookie, "jupyterhub-session-id=abc");
  assert.is_notset(bereq.http.Nb-Origin);
}

// @scope: fetch
// @suite: a bucket object is cached for a year, compressed, without cookies
sub test_bucket_object_is_cached {
  set req.backend = F_static_bucket;
  set req.url = "/static/lab/4105.5144c29f0bbce103fec4.js";
  set req.http.Accept-Encoding = "gzip";
  set beresp.status = 200;
  set beresp.http.Set-Cookie = "a=b";
  set beresp.http.x-amz-request-id = "ABC";
  testing.call_subroutine("vcl_fetch");
  assert.equal(testing.state, "DELIVER");
  assert.equal(beresp.ttl, 31536000s);
  assert.equal(beresp.http.Cache-Control, "public, max-age=31536000, immutable");
  assert.equal(beresp.http.Vary, "Accept-Encoding");
  assert.is_notset(beresp.http.Set-Cookie);
  assert.is_notset(beresp.http.x-amz-request-id);
  assert.true(beresp.gzip);
}

// @scope: fetch
// @suite: fonts are not compressed again, and no gzip without Accept-Encoding
sub test_compression_is_selective {
  set req.backend = F_static_bucket;
  set req.url = "/static/notebook/1cb1c39ea642f26a4dfe.woff2";
  set req.http.Accept-Encoding = "gzip";
  set beresp.status = 200;
  testing.call_subroutine("vcl_fetch");
  assert.equal(testing.state, "DELIVER");
  assert.false(beresp.gzip);

  set req.url = "/static/lab/4105.5144c29f0bbce103fec4.js";
  unset req.http.Accept-Encoding;
  testing.call_subroutine("vcl_fetch");
  assert.false(beresp.gzip);
  assert.equal(beresp.http.Vary, "Accept-Encoding");
}

// @scope: fetch
// @suite: a key the bucket lacks is passed, not stored
sub test_bucket_miss_is_not_cached {
  set req.backend = F_static_bucket;
  set req.url = "/static/lab/4105.5144c29f0bbce103fec4.js";
  // the signer has no ListBucket, so a missing key is a 403
  set beresp.status = 403;
  testing.call_subroutine("vcl_fetch");
  assert.equal(testing.state, "PASS");
  assert.equal(beresp.ttl, 60s);

  set beresp.status = 404;
  testing.call_subroutine("vcl_fetch");
  assert.equal(testing.state, "PASS");
}

// @scope: fetch
// @suite: a pod response is never cached, even one marked immutable
sub test_pod_response_is_never_cached {
  set req.backend = F_apisix;
  set req.url = "/user/u1/static/notebook/4105.5144c29f0bbce103fec4.js";
  set beresp.status = 200;
  set beresp.http.Cache-Control = "public, max-age=31536000, immutable";
  testing.call_subroutine("vcl_fetch");
  assert.equal(testing.state, "PASS");
  assert.is_notset(beresp.http.Vary);
}

// @scope: deliver
// @suite: a bucket miss restarts the request
sub test_bucket_miss_restarts {
  set req.http.Nb-Origin = "bucket";
  set req.http.Nb-Original-Url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  set resp.status = 403;
  testing.call_subroutine("vcl_deliver");
  assert.restart();

  // the bucket was unreachable
  set resp.status = 503;
  testing.call_subroutine("vcl_deliver");
  assert.restart();
}

// @scope: deliver
// @suite: a bucket answer is delivered and names its origin
sub test_bucket_answer_is_delivered {
  set req.http.Nb-Origin = "bucket";
  set req.http.Nb-Original-Url = "/user/u1/static/lab/4105.5144c29f0bbce103fec4.js";
  set resp.status = 200;
  testing.call_subroutine("vcl_deliver");
  assert.equal(testing.state, "DELIVER");
  // then fastly_info.state, which falco does not model
  assert.match(resp.http.X-Nb-Edge, "^bucket ");

  // a conditional request answered from cache
  set resp.status = 304;
  testing.call_subroutine("vcl_deliver");
  assert.equal(testing.state, "DELIVER");
}

// @scope: deliver
// @suite: an error from the pod is delivered, not restarted
sub test_pod_error_is_delivered {
  set req.http.Nb-Origin = "apisix";
  set resp.status = 404;
  testing.call_subroutine("vcl_deliver");
  assert.equal(testing.state, "DELIVER");
  assert.match(resp.http.X-Nb-Edge, "^apisix ");
}
