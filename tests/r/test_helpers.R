# Offline checks of the polite-fetch rules in R/helpers.R. No request leaves the machine: httr2 answers
# from the table below. Run: Rscript tests/r/test_helpers.R   (about 40 seconds: the per-host waits are real)
args <- commandArgs(FALSE)
here <- dirname(normalizePath(sub("--file=", "", grep("--file=", args, value = TRUE)[1])))
source(file.path(here, "..", "..", "R", "helpers.R"))
FC_BLOCKED_FILE <- tempfile(fileext = ".csv")

seen <- character(); times <- list(); answers <- list()
mock <- function(req) {
  u <- req$url; seen[length(seen) + 1] <<- u; times[[length(times) + 1]] <<- Sys.time()
  stopifnot(identical(req$options$useragent, FC_UA))
  a <- answers[[u]]
  if (is.null(a)) stop("unexpected request: ", u)
  if (is.function(a)) a <- a()
  response(status_code = a$status, url = u, headers = a$headers %||% list(), body = charToRaw(a$body %||% ""))
}
reset <- function(a) { seen <<- character(); times <<- list(); answers <<- a; .fc$robots <- list(); .fc$last <- list(); .fc$blocked <- character(); .fc$blocked_loaded <- TRUE }
check <- function(what, ok) { cat(if (isTRUE(ok)) "ok  " else "FAIL", what, "\n"); if (!isTRUE(ok)) quit(status = 1) }

with_mocked_responses(mock, {
  # 1. robots.txt answers 403: the block is recorded and the page is never asked for
  reset(list("https://a.example/robots.txt" = list(status = 403)))
  r <- fc_get("https://a.example/log")
  check("403 on robots.txt: page not fetched", r$status == 0L && identical(seen, "https://a.example/robots.txt"))
  check("403 on robots.txt: host recorded as blocked", "a.example" %in% .fc$blocked && "a.example" %in% read.csv(FC_BLOCKED_FILE)$host)
  r <- fc_get("https://a.example/other")
  check("blocked host: no further request", r$status == 0L && length(seen) == 1)

  # 2. robots.txt answers 500: nothing fetched this run, but not recorded as a block
  reset(list("https://b.example/robots.txt" = list(status = 500)))
  r <- fc_get("https://b.example/log")
  check("500 on robots.txt: page not fetched, no block recorded", r$status == 0L && length(seen) == 1 && !("b.example" %in% .fc$blocked))

  # 3. no robots.txt (404): allowed. A redirect to another host gets that host's robots check, which forbids it
  reset(list("https://c.example/robots.txt" = list(status = 404),
             "https://c.example/log" = list(status = 302, headers = list(location = "https://d.example/log")),
             "https://d.example/robots.txt" = list(status = 200, body = "User-agent: *\nDisallow: /")))
  r <- fc_get("https://c.example/log")
  check("redirect to a host whose robots.txt forbids the path: not followed",
        r$status == 0L && !("https://d.example/log" %in% seen) && "https://d.example/robots.txt" %in% seen)

  # 4. a 503 is retried once, and the retry waits at least the per-host 3 seconds
  n <- 0
  reset(list("https://e.example/robots.txt" = list(status = 404),
             "https://e.example/doc" = function() { n <<- n + 1; if (n == 1) list(status = 503) else list(status = 200, body = "fine") }))
  r <- fc_get("https://e.example/doc")
  gap <- as.numeric(difftime(times[[3]], times[[2]], units = "secs"))
  check(sprintf("503 then 200: one retry, %.1f s after the first try", gap), r$status == 200L && n == 2 && gap >= 3)
  check("body returned after the retry", identical(rawToChar(r$body), "fine"))

  # 5. a 503 twice is returned as 503, with no third try
  n <- 0
  reset(list("https://f.example/robots.txt" = list(status = 404),
             "https://f.example/doc" = function() { n <<- n + 1; list(status = 503) }))
  r <- fc_get("https://f.example/doc")
  check("503 twice: given up after one retry", r$status == 503L && n == 2)

  # 6. a 403 on a page records the block
  reset(list("https://g.example/robots.txt" = list(status = 404), "https://g.example/doc" = list(status = 403)))
  r <- fc_get("https://g.example/doc")
  check("403 on a page: host blocked", r$status == 403L && "g.example" %in% .fc$blocked)

  # 7. a Crawl-delay in robots.txt is honoured over the default
  reset(list("https://h.example/robots.txt" = list(status = 200, body = "User-agent: *\nCrawl-delay: 5\nDisallow: /private"),
             "https://h.example/doc" = list(status = 200, body = "x")))
  r <- fc_get("https://h.example/doc")
  gap <- as.numeric(difftime(times[[2]], times[[1]], units = "secs"))
  check(sprintf("Crawl-delay 5: page asked for %.1f s after robots.txt", gap), r$status == 200L && gap >= 5)
  check("disallowed path not fetched", fc_get("https://h.example/private/x")$status == 0L && length(seen) == 2)
})
cat("all checks passed\n")
