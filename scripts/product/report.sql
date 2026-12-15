-- Only the derived tables in main are shipped. Event IDs never leave temp.
CREATE TEMP TABLE facts AS
SELECT event_name AS event, occurred_at_us AS t, visitor_id AS visitor,
       account_id AS actor, properties_json AS props
FROM src.product_events
WHERE account_id IS NOT (SELECT excluded FROM settings)
   OR account_id IS NULL;
-- Only suppress anonymous views. Other signups on this browser still count.
DELETE FROM facts WHERE actor IS NULL AND visitor IN (
    SELECT visitor_id FROM src.product_events
    WHERE account_id = (SELECT excluded FROM settings) AND visitor_id IS NOT NULL
);
CREATE INDEX temp.by_actor ON facts(actor,event,t);
CREATE INDEX temp.by_visitor ON facts(visitor,event,t);

CREATE TEMP TABLE arrivals AS
SELECT visitor, min(t) AS first_at,
       coalesce(lower(coalesce(json_extract(props,'$.utm_source'),json_extract(props,'$.referrer_domain'))),
                'Direct / Unknown') AS channel
FROM facts WHERE event='landing_page_viewed' GROUP BY visitor;

-- Surrogate keys let Grafana count distinct browsers across arbitrary ranges.
CREATE TABLE visits AS
SELECT DISTINCT a.rowid AS browser, f.t/1000000 AS visited
FROM facts f JOIN arrivals a USING(visitor) WHERE event='landing_page_viewed';
CREATE TABLE acquisition AS
SELECT first_at/1000000 AS arrived, channel, EXISTS(
    SELECT 1 FROM facts f WHERE f.visitor=a.visitor AND event='account_created'
    AND t>=first_at AND t<first_at+7*86400000000
) AS converted FROM arrivals a;

-- Keep attribution account-scoped after signup. A shared browser still converts once.
CREATE UNIQUE INDEX temp.first_touch ON arrivals(visitor);
CREATE TEMP TABLE starts AS
SELECT actor, min(t) AS signup, channel
FROM facts f LEFT JOIN arrivals a ON f.visitor=a.visitor
  AND t>=first_at AND t<first_at+7*86400000000
WHERE event='account_created' GROUP BY actor;
CREATE TEMP TABLE milestones AS
SELECT s.actor, signup, channel,
       min(CASE WHEN event='album_logged' AND t<signup+86400000000 THEN t END) AS activation,
       max(event='profile_created' AND t<signup+86400000000) AS profile,
       max(event='import_started' AND t<signup+86400000000) AS started,
       max(event='tracking_connected' AND t<signup+7*86400000000) AS connected,
       max(event='tracking_working' AND t<signup+7*86400000000) AS working
FROM starts s JOIN facts f ON s.actor=f.actor AND t>=signup GROUP BY s.actor;

CREATE TABLE cohorts AS
SELECT signup/1000000 AS joined, channel, profile, started, activation/1000000 AS activated,
       (activation-signup)/60000000.0 AS minutes, connected, working,
       max(CASE WHEN t>=activation+6*86400000000 AND t<activation+9*86400000000 THEN 1 ELSE 0 END) AS d7,
       max(CASE WHEN t>=activation+28*86400000000 AND t<activation+33*86400000000 THEN 1 ELSE 0 END) AS d30
FROM milestones m LEFT JOIN facts f ON m.actor=f.actor AND event='page_viewed'
GROUP BY m.actor;

CREATE TABLE sections AS
WITH names(section) AS (VALUES ('discovery'),('library'),('releases'),('connections'))
SELECT activation/1000000 AS activated, section, count(f.t) AS views
FROM milestones m CROSS JOIN names LEFT JOIN facts f
  ON f.actor=m.actor AND event='page_viewed' AND json_extract(props,'$.section')=section
  AND t>=activation AND t<activation+7*86400000000
WHERE activation IS NOT NULL GROUP BY m.actor,section;

CREATE TABLE imports AS
WITH credits AS (
    SELECT actor, value AS source_id, count(*) AS listens
    FROM facts, json_each(props,'$.source_ids') WHERE event='album_logged' GROUP BY actor,value
)
SELECT t/1000000 AS finished, json_extract(props,'$.source') AS source,
       json_extract(props,'$.success') AS success, json_extract(props,'$.accepted') AS plays,
       coalesce(listens,0) AS albums
FROM facts LEFT JOIN credits c ON facts.actor=c.actor AND c.source_id=json_extract(props,'$.source_id')
WHERE event='import_completed';
CREATE TABLE report AS SELECT as_of, example FROM settings;
