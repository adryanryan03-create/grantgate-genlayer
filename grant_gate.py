# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from genlayer import *


@allow_storage
@dataclass
class Grant:
    funder: str
    builder: str
    title: str
    criteria_json: str       # canonical JSON list of {"name","weight"}
    total_weight: u256
    threshold_bps: u256      # weighted score needed to approve
    deadline: u256           # unix seconds; claims after this are refused
    status: str              # OPEN / UNDER_REVIEW / APPROVED / REJECTED / APPEALED / FINAL
    created_at: u256


@allow_storage
@dataclass
class Claim:
    grant_id: str
    claimant: str
    evidence_urls_json: str  # canonical JSON list of URLs
    round_no: u256           # 1 = first review, 2 = appeal review
    scores_json: str         # canonical JSON list of per-criterion 0/1/2
    quotes_verified: u256    # how many evidence quotes were found verbatim
    quotes_total: u256
    score_bps: u256          # deterministic weighted score, 0..10000
    verdict: str             # APPROVED / REJECTED
    finding: str
    submitted_at: u256
    reviewed_at: u256


class GrantGate(gl.Contract):
    """
    GrantGate — rubric-scored milestone verification for grants and
    bounties, with a deterministic scoring core and an appeal
    lifecycle.

    WHY THIS EXISTS. Grant programs pay against milestones, but the
    review ("did the builder actually ship what the rubric asked
    for?") happens off-chain in chats and spreadsheets. GrantGate
    puts the rubric itself on-chain: the funder registers weighted
    criteria and a pass threshold BEFORE work is judged, the
    builder submits public evidence URLs, and a validator consensus
    round scores every criterion against the live evidence. The
    payout decision is then a public, reproducible record instead
    of a private judgement call.

    THE MECHANISM — four layers, only one is an LLM:

      1. COMMITTED RUBRIC. create_grant stores up to 5 criteria
         with integer weights, a pass threshold in basis points and
         a hard deadline. The rubric cannot be edited afterwards,
         so neither side can move the goalposts after seeing the
         evidence. Claims submitted after the deadline are refused
         deterministically, before any rendering happens.
      2. CONSENSUS SCORING WITH EXCERPT PROOF. A review round
         renders every evidence URL and an LLM scores each
         criterion 0 (absent), 1 (partial) or 2 (fully met) and
         must cite a short verbatim quote from the evidence for
         every criterion scored above 0. The contract then checks
         each quote DETERMINISTICALLY: normalized quote text must
         appear inside the normalized rendered evidence. A score
         whose quote cannot be found is capped to 0 by the
         contract — the LLM cannot award points for evidence that
         is not actually on the page.
      3. DETERMINISTIC WEIGHTED SCORE. score_bps =
         sum(weight_i * score_i) * 10000 / (2 * sum(weight_i)),
         computed in pure integer arithmetic. APPROVED iff
         score_bps >= threshold_bps. The LLM never decides the
         verdict; it only supplies per-criterion readings.
      4. APPEAL LIFECYCLE. A REJECTED grant may be appealed ONCE
         with fresh evidence URLs; the appeal round re-renders and
         re-scores from scratch and its verdict is FINAL. An
         APPROVED grant is final immediately. Every round is kept
         as its own Claim record, so the full review history —
         scores, quote-verification counts, findings — is
         auditable.

    HOW THIS DIFFERS FROM OUR EARLIER CONTRACTS. FactAnchor
    snapshots page facts; CrossCheck corroborates a claim across
    two pages; QuoteAttest proves a quotation exists; DropCheck
    reads airdrop terms; EventVerify resolves event outcomes;
    PriceGuard computes a numeric deviation between two prices.
    GrantGate's subject is a COMMITTED MULTI-CRITERION RUBRIC: its
    proof is per-criterion excerpt verification plus a weighted
    score against a pre-registered threshold, and its lifecycle is
    a funder/builder claim-and-appeal state machine. No earlier
    contract has weighted criteria, a pass threshold, or an appeal
    round.
    """

    grants: TreeMap[str, Grant]
    grant_ids: DynArray[str]
    grant_count: u256
    claims: TreeMap[str, Claim]
    claim_count_total: u256
    claim_index_lists: TreeMap[str, str]

    MAX_CRITERIA = 5
    MAX_EVIDENCE = 3

    def __init__(self):
        self.grant_count = u256(0)
        self.claim_count_total = u256(0)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _now(self) -> int:
        try:
            raw = gl.message_raw.get("datetime")
            if raw:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
        except Exception:
            pass
        return int(time.time())

    def _validate_url(self, url: str) -> str:
        cleaned = url.strip()
        if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
            raise Exception("URL must start with http:// or https://")
        if len(cleaned) > 512:
            raise Exception("URL must be at most 512 characters")
        return cleaned

    def _normalize(self, text: str) -> str:
        # Deterministic normalization for excerpt containment:
        # lowercase, collapse every run of non-alphanumerics to one
        # space. Applied identically to quotes and page text.
        out = []
        last_space = True
        for ch in str(text).lower():
            if ch.isalnum():
                out.append(ch)
                last_space = False
            elif not last_space:
                out.append(" ")
                last_space = True
        return "".join(out).strip()

    def _parse_criteria(self, criteria_json: str):
        try:
            raw = json.loads(criteria_json)
        except Exception:
            raise Exception("criteria_json must be a JSON list")
        if not isinstance(raw, list) or len(raw) < 1 or len(raw) > self.MAX_CRITERIA:
            raise Exception("Provide between 1 and 5 criteria")
        criteria = []
        total = 0
        for item in raw:
            if not isinstance(item, dict):
                raise Exception("Each criterion must be an object")
            name = str(item.get("name", "")).strip()
            if len(name) < 4 or len(name) > 160:
                raise Exception("Criterion name must be 4..160 characters")
            try:
                weight = int(item.get("weight", 0))
            except Exception:
                raise Exception("Criterion weight must be an integer")
            if weight < 1 or weight > 100:
                raise Exception("Criterion weight must be 1..100")
            criteria.append({"name": name, "weight": weight})
            total += weight
        return criteria, total

    def _parse_evidence(self, evidence_json: str):
        try:
            raw = json.loads(evidence_json)
        except Exception:
            raise Exception("evidence_urls_json must be a JSON list")
        if not isinstance(raw, list) or len(raw) < 1 or len(raw) > self.MAX_EVIDENCE:
            raise Exception("Provide between 1 and 3 evidence URLs")
        urls = []
        for u in raw:
            urls.append(self._validate_url(str(u)))
        return urls

    def _review(self, grant: Grant, criteria, evidence_urls) -> dict:
        # One consensus review round. Validators re-render the same
        # evidence and must agree on the per-criterion scores and on
        # which cited quotes are actually present in the evidence.
        criteria_lines = "\n".join(
            f"{i + 1}. (weight {c['weight']}) {c['name']}"
            for i, c in enumerate(criteria)
        )
        n = len(criteria)

        def run_review() -> str:
            pages = []
            for url in evidence_urls:
                pages.append(str(gl.nondet.web.render(url, mode="text"))[:6000])
            evidence_text = "\n\n--- EVIDENCE PAGE ---\n\n".join(pages)
            task = f"""
You are scoring a grant milestone claim against a committed rubric.
Use ONLY the evidence content below; never guess and never rely on
prior knowledge.

Grant: {grant.title}

Rubric criteria:
{criteria_lines}

Evidence pages:
{evidence_text}

For EACH criterion, in order, give:
- "score": 2 if the evidence fully shows the criterion is met,
  1 if it is only partially shown, 0 if it is absent or contradicted.
- "quote": if score is 1 or 2, a SHORT verbatim excerpt (max 120
  characters) copied EXACTLY from the evidence that supports the
  score; if score is 0, exactly "".

Respond in JSON:
{{
    "scores": [int, ...],  // exactly {n} integers, each 0, 1 or 2
    "quotes": [str, ...],  // exactly {n} strings, aligned with scores
    "finding": str         // ONE short sentence (max 200 chars)
}}
It is mandatory that you respond only using the JSON format above,
nothing else. Your output must be only JSON without any formatting
prefix or suffix, perfectly parsable by a JSON parser.
            """
            result = gl.nondet.exec_prompt(task).replace("```json", "").replace("```", "")
            parsed = json.loads(result)
            scores = parsed.get("scores", [])
            quotes = parsed.get("quotes", [])
            # Deterministic excerpt proof, run identically by leader
            # and validators on their own render: a score above 0
            # whose quote is not found verbatim (normalized) in the
            # evidence is capped to 0.
            haystack = self._normalize(evidence_text)
            final_scores = []
            verified = 0
            total_quotes = 0
            for i in range(n):
                try:
                    s = int(scores[i]) if i < len(scores) else 0
                except Exception:
                    s = 0
                if s < 0:
                    s = 0
                if s > 2:
                    s = 2
                q = str(quotes[i]) if i < len(quotes) else ""
                if s > 0:
                    total_quotes += 1
                    nq = self._normalize(q)
                    if len(nq) >= 12 and nq in haystack:
                        verified += 1
                    else:
                        s = 0
                final_scores.append(s)
            return json.dumps(
                {
                    "scores": final_scores,
                    "quotes_verified": verified,
                    "quotes_total": total_quotes,
                    "finding": str(parsed.get("finding", ""))[:240],
                },
                sort_keys=True,
            )

        reviewed = json.loads(
            gl.eq_principle.prompt_comparative(
                run_review,
                principle=(
                    "Both outputs are JSON rubric reviews of the same "
                    "evidence. They are equivalent if the scores list "
                    "is exactly identical and quotes_verified and "
                    "quotes_total are exactly identical. The finding "
                    "may differ in wording. Any difference in a "
                    "criterion score or in the quote counts means the "
                    "outputs are NOT equivalent."
                ),
            )
        )
        scores = [int(s) for s in reviewed.get("scores", [])]
        while len(scores) < n:
            scores.append(0)
        return {
            "scores": scores[:n],
            "quotes_verified": int(reviewed.get("quotes_verified", 0)),
            "quotes_total": int(reviewed.get("quotes_total", 0)),
            "finding": str(reviewed.get("finding", "")).strip()
            or "Review completed against the committed rubric.",
        }

    def _record_claim(self, grant_id, grant, criteria, evidence_urls, round_no):
        review = self._review(grant, criteria, evidence_urls)
        # Deterministic weighted score in basis points.
        weighted = 0
        for i, c in enumerate(criteria):
            weighted += c["weight"] * review["scores"][i]
        total_weight = int(grant.total_weight)
        score_bps = (weighted * 10000) // (2 * total_weight) if total_weight else 0
        verdict = "APPROVED" if score_bps >= int(grant.threshold_bps) else "REJECTED"
        now = self._now()
        index = str(int(self.claim_count_total))
        self.claims[index] = Claim(
            grant_id=grant_id,
            claimant=str(gl.message.sender_address),
            evidence_urls_json=json.dumps(evidence_urls),
            round_no=u256(round_no),
            scores_json=json.dumps(review["scores"]),
            quotes_verified=u256(review["quotes_verified"]),
            quotes_total=u256(review["quotes_total"]),
            score_bps=u256(score_bps),
            verdict=verdict,
            finding=review["finding"][:240],
            submitted_at=u256(now),
            reviewed_at=u256(now),
        )
        self.claim_count_total = u256(int(self.claim_count_total) + 1)
        if grant_id in self.claim_index_lists and self.claim_index_lists[grant_id]:
            self.claim_index_lists[grant_id] = (
                self.claim_index_lists[grant_id] + "," + index
            )
        else:
            self.claim_index_lists[grant_id] = index
        return verdict

    # ------------------------------------------------------------------
    # Public write methods — the state machine
    # ------------------------------------------------------------------

    @gl.public.write
    def create_grant(
        self,
        builder: str,
        title: str,
        criteria_json: str,
        threshold_bps: int,
        deadline: int,
    ) -> None:
        clean_title = title.strip()
        if len(clean_title) < 4 or len(clean_title) > 160:
            raise Exception("Title must be 4..160 characters")
        clean_builder = builder.strip()
        if len(clean_builder) < 4 or len(clean_builder) > 128:
            raise Exception("Builder identifier must be 4..128 characters")
        criteria, total = self._parse_criteria(criteria_json)
        threshold = int(threshold_bps)
        if threshold < 1 or threshold > 10000:
            raise Exception("threshold_bps must be 1..10000")
        now = self._now()
        dl = int(deadline)
        if dl <= now:
            raise Exception("Deadline must be in the future")
        grant_id = str(int(self.grant_count))
        self.grant_count = u256(int(self.grant_count) + 1)
        self.grants[grant_id] = Grant(
            funder=str(gl.message.sender_address),
            builder=clean_builder,
            title=clean_title,
            criteria_json=json.dumps(criteria),
            total_weight=u256(total),
            threshold_bps=u256(threshold),
            deadline=u256(dl),
            status="OPEN",
            created_at=u256(now),
        )
        self.grant_ids.append(grant_id)

    @gl.public.write
    def submit_claim(self, grant_id: str, evidence_urls_json: str) -> None:
        clean_id = grant_id.strip()
        if clean_id not in self.grants:
            raise Exception("Grant not found")
        grant = self.grants[clean_id]
        if grant.status != "OPEN":
            raise Exception("Only an OPEN grant accepts a first claim")
        if self._now() > int(grant.deadline):
            raise Exception("The grant deadline has passed")
        evidence_urls = self._parse_evidence(evidence_urls_json)
        criteria = json.loads(grant.criteria_json)
        verdict = self._record_claim(clean_id, grant, criteria, evidence_urls, 1)
        grant.status = "APPROVED" if verdict == "APPROVED" else "REJECTED"
        self.grants[clean_id] = grant

    @gl.public.write
    def appeal_claim(self, grant_id: str, evidence_urls_json: str) -> None:
        clean_id = grant_id.strip()
        if clean_id not in self.grants:
            raise Exception("Grant not found")
        grant = self.grants[clean_id]
        if grant.status != "REJECTED":
            raise Exception("Only a REJECTED grant can be appealed, once")
        evidence_urls = self._parse_evidence(evidence_urls_json)
        criteria = json.loads(grant.criteria_json)
        self._record_claim(clean_id, grant, criteria, evidence_urls, 2)
        grant.status = "FINAL"
        self.grants[clean_id] = grant

    # ------------------------------------------------------------------
    # Public view methods
    # ------------------------------------------------------------------

    def _grant_dict(self, grant_id: str, g: Grant) -> dict:
        return {
            "grant_id": grant_id,
            "funder": g.funder,
            "builder": g.builder,
            "title": g.title,
            "criteria": json.loads(g.criteria_json),
            "total_weight": int(g.total_weight),
            "threshold_bps": int(g.threshold_bps),
            "deadline": int(g.deadline),
            "status": g.status,
            "created_at": int(g.created_at),
        }

    @gl.public.view
    def get_grant(self, grant_id: str) -> dict:
        if grant_id not in self.grants:
            raise Exception("Grant not found")
        return self._grant_dict(grant_id, self.grants[grant_id])

    @gl.public.view
    def get_grant_count(self) -> int:
        return int(self.grant_count)

    @gl.public.view
    def list_grants(self, offset: str, limit: str) -> dict:
        try:
            off = int(offset)
            lim = int(limit)
        except Exception:
            raise Exception("offset and limit must be integers")
        if off < 0:
            raise Exception("offset must be >= 0")
        if lim < 1:
            lim = 1
        if lim > 100:
            lim = 100
        total = int(self.grant_count)
        entries = []
        for i in range(off, min(off + lim, total)):
            gid = self.grant_ids[i]
            g = self.grants[gid]
            entries.append(
                {
                    "grant_id": gid,
                    "title": g.title,
                    "builder": g.builder,
                    "status": g.status,
                    "threshold_bps": int(g.threshold_bps),
                    "deadline": int(g.deadline),
                }
            )
        return {
            "total": total,
            "offset": off,
            "limit": lim,
            "returned": len(entries),
            "entries": entries,
        }

    @gl.public.view
    def get_claim_count(self) -> int:
        return int(self.claim_count_total)

    @gl.public.view
    def get_grant_claims(self, grant_id: str) -> dict:
        if grant_id in self.claim_index_lists and self.claim_index_lists[grant_id]:
            indices = self.claim_index_lists[grant_id].split(",")
        else:
            indices = []
        entries = []
        for idx in indices:
            c = self.claims[idx]
            entries.append(
                {
                    "index": int(idx),
                    "claimant": c.claimant,
                    "evidence_urls": json.loads(c.evidence_urls_json),
                    "round_no": int(c.round_no),
                    "scores": json.loads(c.scores_json),
                    "quotes_verified": int(c.quotes_verified),
                    "quotes_total": int(c.quotes_total),
                    "score_bps": int(c.score_bps),
                    "verdict": c.verdict,
                    "finding": c.finding,
                    "submitted_at": int(c.submitted_at),
                    "reviewed_at": int(c.reviewed_at),
                }
            )
        return {"grant_id": grant_id, "total": len(entries), "entries": entries}
