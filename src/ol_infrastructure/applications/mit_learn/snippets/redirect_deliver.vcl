if (obj.status == 601) {
  set obj.status = 301;
  set obj.http.Location = "https://" + req.http.host + req.http.redirect_dest;
  # A 301 without Cache-Control is kept by browsers indefinitely. The /news
  # pieces moved to /articles are cached for a week, so the redirect can still
  # be changed or removed.
  if (req.url.path ~ "^/news/") {
    set obj.http.Cache-Control = "max-age=604800";
  }
  return(deliver);
}
