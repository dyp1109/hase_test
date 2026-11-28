-- Run from the repository root:
-- sqlite3 data/branches.sqlite < scripts/branch_service_summary.sql
-- Creates a reusable view; source tables are unchanged.
-- English lookup labels are used. Raw codes remain available for validation.
-- Empty source values remain empty/NULL; they are not interpreted as 'No'.

DROP VIEW IF EXISTS branch_service_summary;

CREATE VIEW branch_service_summary AS
SELECT
    l.id AS location_id,
    l.site_code,
    l.site_name_en,
    l.site_name_zh,
    l.site_name_cn,
    l.site_address_en,
    l.site_address_zh,
    l.site_address_cn,
    l.district AS district_code,
    d.name_en AS district_name,
    l.sub_district AS sub_district_code,
    sd.name_en AS sub_district_name,
    -- Reusable free-text location search; NULL labels must not null the whole value.
    coalesce(l.site_address_en, '') || ' | ' ||
    coalesce(l.site_name_en, '') || ' | ' ||
    coalesce(d.name_en, '') || ' | ' ||
    coalesce(sd.name_en, '') AS search_text_en,
    -- Source coordinates are TEXT. Preserve them to avoid silently converting
    -- invalid values to zero; consumers can validate and cast for distance use.
    l.lat AS latitude,
    l.lng AS longitude,
    l.outlet_type AS outlet_type_code,
    o.name_en AS outlet_type_name,

    -- Preserve source flags: Y, N, or unspecified empty strings.
    l.personal_accounts_opening,
    l.counter AS counter_service,
    l.wealth_management,
    l.securities AS securities_service,
    l.safe_box AS safe_deposit_box_service,
    l.cash_deposit AS cash_deposit_machine,
    l.cheque_deposit AS cheque_deposit_status_or_cutoff,
    l.auto_teller AS atm_type_code,
    CASE l.auto_teller
        WHEN 'Y' THEN 'ATM'
        WHEN 'Y*' THEN 'ATM with RMB'
        WHEN 'YFCM' THEN 'ATM with foreign currency'
        WHEN 'N' THEN 'Not available'
        ELSE NULL
    END AS atm_type_name,
    l.coput AS passbook_update_machine,
    l.esc AS counter_eticketing,
    l.soc AS social_caring_counter,
    l.vnatm AS voice_navigation_atm,
    l.disable AS barrier_free_access_flag,
    l.cash_deposit_currency,
    l.cash_withdrawal_currency,
    l.network AS network_codes,
    l."function" AS function_codes,
    (
        SELECT group_concat(k.name_en, '; ')
        FROM lookup_entries AS k
        WHERE k.category = 'FunctionType/Function'
          AND instr(',' || replace(l."function", ' ', '') || ',',
                    ',' || k.code || ',') > 0
    ) AS function_names,

    l.service_hour_weekdays AS branch_hours_weekdays,
    l.service_hour_sat AS branch_hours_saturday,
    l.service_hour_sun AS branch_hours_sunday,
    l.amb_service_hour_en AS self_service_hours_en,
    l.amb_service_hour_zh AS self_service_hours_zh,
    l.amb_service_hour_cn AS self_service_hours_cn,
    l.service_hour_remark_en,
    l.service_hour_remark_zh,
    l.service_hour_remark_cn,

    l.barrier_free_access_branch AS branch_accessibility_codes,
    (
        SELECT group_concat(k.name_en, '; ')
        FROM lookup_entries AS k
        WHERE k.category = 'BarrierFreeAccessType/BarrierFreeAccess'
          AND instr(',' || replace(l.barrier_free_access_branch, ' ', '') || ',',
                    ',' || k.code || ',') > 0
    ) AS branch_accessibility_names,
    l.barrier_free_access_atm AS atm_accessibility_codes,
    (
        SELECT group_concat(k.name_en, '; ')
        FROM lookup_entries AS k
        WHERE k.category = 'BarrierFreeAccessType/BarrierFreeAccess'
          AND instr(',' || replace(l.barrier_free_access_atm, ' ', '') || ',',
                    ',' || k.code || ',') > 0
    ) AS atm_accessibility_names,
    l.notification_en,
    l.notification_zh,
    l.notification_cn,
    l.remark_en,
    l.remark_zh,
    l.remark_cn
FROM locations AS l
LEFT JOIN lookup_entries AS d
    ON d.category = 'DistrictGroup/District' AND d.code = l.district
LEFT JOIN lookup_entries AS sd
    ON sd.category = 'DistrictGroup/SubDistrict' AND sd.code = l.sub_district
LEFT JOIN lookup_entries AS o
    ON o.category = 'OutletTypeForBranchAndAtm/Outlet'
   AND o.code = l.outlet_type;

-- Preview useful fields. Use location_id to join back to raw source evidence.
SELECT location_id, site_name_en, sub_district_name,
       counter_service, cash_deposit_machine,
       cheque_deposit_status_or_cutoff, branch_hours_saturday,
       self_service_hours_en, branch_accessibility_names
FROM branch_service_summary
ORDER BY location_id
LIMIT 10;

-- Example: locations in Central & Western offering cash deposit machines.
-- SELECT site_name_en, site_address_en, cash_deposit_currency,
--        self_service_hours_en, notification_en, remark_en
-- FROM branch_service_summary
-- WHERE sub_district_name = 'Central & Western'
--   AND cash_deposit_machine = 'Y';
