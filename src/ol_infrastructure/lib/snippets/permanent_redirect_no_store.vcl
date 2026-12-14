# Chrome keeps a 301 or 308 that has no Cache-Control for good, and Safari for a
# year, so the redirect could never be changed or removed. Default those to
# no-store, keeping any Cache-Control the backend or an earlier snippet set.
# Only the response to the client changes: a shield passes its response to the
# edge untouched, so Fastly caches redirects exactly as before.
if (fastly.ff.visits_this_service == 0 &&
    (resp.status == 301 || resp.status == 308) &&
    !resp.http.Cache-Control) {
  set resp.http.Cache-Control = "no-store";
}
