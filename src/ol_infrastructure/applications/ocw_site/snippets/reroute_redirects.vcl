# Redirects are raised as `error <status> "<location>"`
if (obj.status == 301 || obj.status == 302 || obj.status == 307) {
  set obj.http.Location = obj.response;
  # Keep every redirect reversible, the course redirects to Learn above all:
  # browsers hold on to a 301 without cache headers indefinitely. Fastly does
  # not cache the redirects raised in vcl_recv. The 404 rewrite raises its
  # redirects on the shield, and Surrogate-Control keeps the edge's copy to 10
  # minutes instead of the service's one-day default.
  set obj.http.Cache-Control = "no-store";
  set obj.http.Surrogate-Control = "max-age=600";
  return(deliver);
}
