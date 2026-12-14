# GrantGate — Rubric-Scored Milestone Verification

A GenLayer Intelligent Contract that puts the grant rubric itself
on-chain: the funder registers weighted criteria, a pass threshold
(in basis points) and a hard deadline **before** work is judged; the
builder submits public evidence URLs; a validator consensus round
scores every criterion 0/1/2 against the live evidence and must cite
a verbatim quote for every point awarded.

## Mechanism

1. **Committed rubric** — up to 5 weighted criteria, threshold and
   deadline are immutable after `create_grant`. Late claims are
   refused deterministically, before any rendering.
2. **Consensus scoring with excerpt proof** — validators render the
   evidence pages and score each criterion. The contract checks each
   cited quote deterministically (normalized containment in the
   rendered evidence); a score whose quote is not found is capped
   to 0 by contract code.
3. **Deterministic weighted score** —
   `score_bps = sum(weight_i * score_i) * 10000 / (2 * sum(weight_i))`.
   APPROVED iff `score_bps >= threshold_bps`. The LLM never decides
   the verdict.
4. **Appeal lifecycle** — a REJECTED grant may be appealed once with
   fresh evidence; the appeal verdict is FINAL. Every round is kept
   as an auditable Claim record.

## Live deployment (StudioNet)

- Contract: `0x5Ae2760fF9C1cA2AeE45DD07fC60FB1Fd9F0E7eE`
- Explorer: https://explorer-studio.genlayer.com/address/0x5Ae2760fF9C1cA2AeE45DD07fC60FB1Fd9F0E7eE
- Deploy tx: `0xf5f986527d505c94e590a6121983482c37fa63b8dfa58041d37cac1d53a1c081`

## Methods

Write: `create_grant(builder, title, criteria_json, threshold_bps, deadline)`,
`submit_claim(grant_id, evidence_urls_json)`,
`appeal_claim(grant_id, evidence_urls_json)`.
View: `get_grant`, `get_grant_count`, `list_grants(offset, limit)`,
`get_claim_count`, `get_grant_claims(grant_id)`.

`criteria_json` is a JSON list of `{"name": ..., "weight": 1..100}`
(max 5). `evidence_urls_json` is a JSON list of 1–3 URLs.
