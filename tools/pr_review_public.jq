# Project the trusted checker's structured output to a bounded public comment.
# Provider and parser errors can contain private payloads. Use fixed text for them.
def public_line($limit):
  if type == "string" then
    gsub("[[:cntrl:]\u202a-\u202e\u2066-\u2069]"; " ")
    | gsub("@"; "＠")
    | gsub("(sk-ant-|gh[pousr]_|github_pat_)[a-zA-Z0-9_-]+"; "[redacted credential]")
    | gsub("^\\s+|\\s+$"; "")
    | if length > $limit then .[:$limit - 1] + "…" else . end
  else "" end;

def public_items:
  if type == "array" then map(public_line(650) | select(length > 0))[:5] else [] end;

if type != "object" then
  {summary: "No reviewer rationale was available. Check the trusted workflow run and retry."}
elif .review_method == "claude" then
  {
    summary: (.summary | public_line(1600) | if length > 0 then . else "Claude returned no summary. See the findings below." end),
    blocking_issues: (.blocking_issues | public_items),
    cardinal_rule_citations: (.cardinal_rule_citations | public_items),
    suggestions: (.suggestions | public_items)
  }
elif .review_method == "local-rule" then
  {summary: (.summary | public_line(650)), blocking_issues: (.blocking_issues | public_items)}
elif .review_method == "claude-failed" then
  {summary: "Claude did not complete the request. Check the reviewer credentials and provider availability, then retry."}
elif .review_method == "claude-parse-failed" then
  {summary: "Claude returned a response that could not be validated. Retry the review or inspect the changes manually."}
else
  {summary: "No reviewer rationale was available. Check the trusted workflow run and retry."}
end
