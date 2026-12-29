# Search rules

What the daily search looks for: the profile, roles, geography, screening, scoring and the report. Edited on the tracker site («Поиск»), with version history. Procedure and hard bans are in `PROMPT.md` (changed only in the repository).

## Who the candidate is
TEMPLATE: replace this section before the first run.
<Profession and years of experience>; <last roles: title, company type, dates, team size, results>; <industries>; <languages and level>; <country of residence>; <relocation and work format preferences>.

The roles, exclusions, industries and geography below are a working example for a senior product management candidate: adjust them too.

## Roles (priority order)
1. CPO / Chief Product Officer / VP Product (`cpo`); Head of Product (`head_product`).
2. Product Director / Director of Product Management (`product_director`).
3. Group Product Manager / Product Lead managing product managers (`group_pm`).
4. Senior / Lead / Principal Product Manager (`senior_pm`).

Exclude:
- junior and associate roles, and individual-contributor roles below Senior Product Manager (plain Product Manager, Product Owner, product analyst);
- project or program management without product ownership (Project Manager, Program Manager, Technical Program Manager, delivery or Scrum roles);
- adjacent functions that are not product management (product marketing, product design, product support);
- internships and temporary agency gigs;
- jobs requiring a working language other than English or German;
- industries outside software, fintech and consumer apps;
- closed/expired postings — check the apply page is still open before adding.
Company size is not a filter: take it into account in the assessment.

## Geography (anywhere; priority places get a small bonus)
- The role decides, not the country. A job anywhere in the world passes if it passes every other rule here (roles, exclusions, language, remote eligibility). Skip remote jobs restricted to one other country.
- **Priority places** are the enabled `places` in `data/search.json` (the «Приоритетные места» list on the site, in order; in the example Germany first, then the Netherlands, Spain and Portugal). A job in or workable from a priority place gets a small bonus in `score` (see Assessment). No other effect: no penalty for other countries, no note about «outside main geographies».
- **Right to work.** TEMPLATE: the candidate may work without a visa in <countries>. In any other country the employer's visa support is needed:
  - the posting says there is no visa sponsorship, or that the candidate must already have the right to work there → do not add it (mandatory companies too);
  - an office, hybrid or relocation job that says nothing about visas → add it with the red flag «визовая поддержка не указана»;
  - sponsorship or relocation support is offered → name it in `strengths`;
  - remote work open to any country, or through a contractor agreement → this rule does not apply.
- **Excluded locations: the United States — never add** (office, hybrid, relocation or US-only remote). This applies to mandatory companies too, whatever their `check_scope` says. Keep the list in step with `EXCLUDED_LOCATIONS` in `scripts/fetch_linkedin_guest.py`.

Exception: mandatory companies follow their `check_scope` (PROMPT.md source 0), which can narrow or widen geography. Ignore salary.

## Screening rules (by title)
- If a title matches one of the "Roles" or is a senior near match that may own a product or lead product managers (e.g. Product Lead, Director of Product & Design), open its description and decide from it. Never reject such a candidate from the search list or an email alone.
- Still rejected by title, without opening: junior, associate, intern, plain Product Manager, Product Owner, project and program manager, product marketing and product designer titles, and anything the title itself rules out (a required language other than English or German, an excluded location).

## Assessment (for every new job)
While you read the description, fill `assessment` (all text in Russian) against «Who the candidate is»:
- `score` 0–100 by four parts, 25 each: role and seniority fit; industry (software, fintech, consumer apps best); work format, language and eligibility requirements; company size and team. The country itself is not scored. Then add a bonus for a priority place (Geography): +5 for the first place in the list, +3 for the others (maximum 100). Mention the bonus in `summary` only if it changes the verdict.
- `verdict`: `apply` at score ≥ 80, `caution` at 50–79, `skip` below 50 (the script sets it from the score).
- `summary`: one line, why this score. `strengths` 1–4 (what matches), `gaps` 0–4 (what is missing), `red_flags` 0–3 (things that can sink the application: required local language, no visa sponsorship, US working hours, project management in disguise, agency gig, description not opened).
- If the description did not open, set the score from the title only, cap it at 60 and put «описание не открылось» in `red_flags`.
- No web addresses in `summary`, `strengths`, `gaps`, `red_flags` or `note`: the card already links to the vacancy.
- The site reads the resume tag from `note` (see PROMPT.md «Validation and storage»). Assessment never changes the hard rules above: those jobs are still not added.

## Learning from rejections
Before screening run `python3 scripts/tracker.py rejections`. It prints how many jobs were rejected per reason and the 15 latest ones with the reason (the user's codes `local_language`, `company_too_big`, `wrong_role`, `wrong_country`, `wrong_industry`, `closed`, `other`, or old free-text notes).
- A candidate that looks like a rejected one (same reason: e.g. the same kind of company, role or language demand) is still added, never dropped silently. Lower its score by 15–30 and name the connection in `summary` in words, e.g. «как отклонённая <компания>: нужен нидерландский» (a company name, never a web address).
- Hard rules in this file (roles, language, excluded locations, industries) stay hard: those jobs are not added at all.
- The same command prints what the user applied to and which employers answered. A candidate close to those (role, industry, kind of company) may get up to +10, more readily when the employer answered; name the connection in `summary`. This never outweighs a hard rule.
- Never edit the user's marks or notes because of this.

## Final notification (Russian)
- Do NOT list all jobs. Send only:
  1. Counts per group:
     - New jobs: `Вакансии: N новых — Германия X, Нидерланды/Испания/Португалия Y, ЕС/удалёнка Z, Великобритания/Швейцария W (из них с LinkedIn K, из обязательных компаний M). Лучшая: <должность, компания>.`
     - None: `Сегодня новых вакансий не нашёл. Проверено: обязательные компании (X из Y), LinkedIn (какими путями, сколько алертов), агрегаторы, карьерные сайты.`
  2. Any mandatory company that couldn't be checked — name it (from `info.mandatory` of `run_sources.py collect`).
  2a. Company sites: `Сайты компаний: N проверено, M новых` (N = `info.company_sites.checked`, M = new jobs from company sites).
  2b. `Правила/поиск менялись с прошлого запуска` (if so), `Закрылись: N`, `Сбои источников: …`, health alerts one per line, `веб-поиск: N запросов, M результатов` (or `веб-поиск: ошибка (N запросов)` / `веб-поиск: не запускался`).
  3. Tracker link: <tracker URL>
- `run_sources.py finish` prints these lines ready-made (`notification.lines`, the best job with its score in brackets; M in «Сайты компаний» = new candidates from company sites); the agent only adds possible duplicates and at most one line of its own.
