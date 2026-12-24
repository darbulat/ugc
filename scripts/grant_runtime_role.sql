-- Run inside the install transaction or with psql --single-transaction
-- after a --no-acl restore to a fresh database on the same cluster.
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '3s';
DO $install$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_roles r WHERE rolname = 'ugc_runtime'
          AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication
                   OR rolbypassrls OR rolinherit)
          AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member = r.oid)
    ) THEN
        RAISE EXCEPTION 'Missing or unsafe application role';
    END IF;
    IF has_schema_privilege('ugc_runtime', 'public', 'CREATE')
       OR has_database_privilege('ugc_runtime', current_database(), 'CREATE')
       OR has_parameter_privilege('ugc_runtime', 'session_replication_role', 'SET')
       OR EXISTS (
           SELECT FROM pg_class c
           WHERE c.relnamespace = 'public'::regnamespace
             AND c.relkind IN ('r', 'p')
             AND (has_table_privilege('ugc_runtime', c.oid, 'DELETE,TRUNCATE,TRIGGER')
                  OR has_any_column_privilege('ugc_runtime', c.oid, 'UPDATE,INSERT'))
       )
    THEN
        RAISE EXCEPTION 'Unsafe inherited privileges for application role';
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO ugc_runtime', current_database());
END
$install$;
GRANT USAGE ON SCHEMA public TO ugc_runtime;
GRANT SELECT (version_num) ON public.alembic_version TO ugc_runtime;
GRANT SELECT ON public.order_first_selection_contacts TO ugc_runtime;
-- Logical restores made with --no-acl omit the migration's REVOKE.
REVOKE ALL ON FUNCTION public.lock_payout_obligation(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.lock_payout_obligation(uuid) TO ugc_runtime;

-- Explicit inventory. New tables receive no automatic application grants.
GRANT SELECT, INSERT ON
    public.accompaniment_lead_attempts,
    public.accompaniment_lead_outcomes,
    public.accompaniment_lead_reviews,
    public.accompaniment_leads,
    public.audit_log,
    public.campaign_analytics_actions,
    public.campaign_analytics_commands,
    public.campaign_analytics_events,
    public.campaign_analytics_paid_pilots,
    public.campaign_analytics_sources,
    public.campaign_consent_events,
    public.campaign_digest_attempts,
    public.campaign_digest_outcomes,
    public.campaign_digest_requests,
    public.campaign_draft_commands,
    public.campaign_draft_revisions,
    public.campaign_drafts,
    public.campaign_foundation_commands,
    public.campaign_policy_events,
    public.campaign_publisher_events,
    public.campaign_runtime_attempts,
    public.campaign_runtime_capacity,
    public.campaign_runtime_commands,
    public.campaign_runtime_decisions,
    public.campaign_runtime_jobs,
    public.campaign_runtime_outcomes,
    public.campaign_runtime_responses,
    public.campaign_runtime_states,
    public.campaign_runtime_submissions,
    public.campaign_runtime_transport_observations,
    public.checkout_authorization_reviews,
    public.checkout_authorizations,
    public.checkout_link_attempts,
    public.checkout_link_results,
    public.checkout_paid_inbox,
    public.checkout_paid_notice_attempts,
    public.checkout_paid_notice_results,
    public.checkout_requests,
    public.financial_accompaniment_management_reviews,
    public.financial_accompaniment_refund_applications,
    public.financial_accompaniment_refund_commands,
    public.financial_accompaniment_refund_observations,
    public.financial_audit_events,
    public.financial_client_assessments,
    public.financial_collaboration_events,
    public.financial_collaboration_notices,
    public.financial_collaboration_schedules,
    public.financial_correction_cases,
    public.financial_correction_commands,
    public.financial_correction_events,
    public.financial_correction_requests,
    public.financial_manual_grant_commands,
    public.financial_manual_grants,
    public.financial_movements,
    public.financial_notice_attempts,
    public.financial_notice_outcomes,
    public.financial_obligation_maturity,
    public.financial_obligations,
    public.financial_override_commands,
    public.financial_override_events,
    public.financial_payout_allocations,
    public.financial_payout_commands,
    public.financial_payout_events,
    public.financial_payout_intents,
    public.financial_payout_movement_links,
    public.financial_payout_outcomes,
    public.financial_payout_requests,
    public.financial_payout_requirement_contracts,
    public.financial_payout_requirements,
    public.financial_payout_requisites,
    public.financial_payout_requisites_acceptances,
    public.financial_payout_settlements,
    public.financial_payout_terms_documents,
    public.financial_physical_proof_claims,
    public.financial_policy_versions,
    public.financial_rate_overrides,
    public.financial_refund_applications,
    public.financial_refund_component_applications,
    public.financial_refund_intent_approvals,
    public.financial_refund_intents,
    public.financial_refund_liability_assessments,
    public.financial_refund_match_approvals,
    public.financial_refund_matches,
    public.financial_refund_observations,
    public.financial_refund_original_assessments,
    public.financial_repayment_applications,
    public.financial_repayment_commands,
    public.financial_repayment_observations,
    public.financial_review_cases,
    public.financial_review_commands,
    public.financial_review_resolutions,
    public.financial_selection_closures,
    public.financial_selection_schedules,
    public.financial_work_assessments,
    public.legacy_financial_case_events,
    public.legal_evidence,
    public.manager_subscription_events,
    public.messenger_link_challenges,
    public.messenger_link_claims,
    public.messenger_link_commands,
    public.messenger_link_events,
    public.messenger_link_native_attempts,
    public.messenger_link_native_results,
    public.order_creator_invite_partners,
    public.order_intake_receipts,
    public.order_invite_staff_deliveries,
    public.paid_replacement_allocations,
    public.paid_replacement_commands,
    public.paid_replacement_contacts,
    public.paid_replacement_decisions,
    public.paid_replacement_requests,
    public.paid_selection_accepted_deliveries,
    public.paid_selection_delivery_attempts,
    public.paid_selection_delivery_outcomes,
    public.paid_selection_interests,
    public.rate_snapshots,
    public.referral_binding_corrections,
    public.referral_income_entries,
    public.user_referral_bindings
TO ugc_runtime;

GRANT SELECT, INSERT, UPDATE ON
    public.accompaniment_lead_deliveries,
    public.accompaniment_lead_outbox,
    public.advertiser_profiles,
    public.blogger_profiles,
    public.blogger_ratings,
    public.bot_texts,
    public.browser_checkout_attempts,
    public.browser_checkout_links,
    public.browser_only_orders,
    public.campaign_digest_jobs,
    public.checkout_paid_notices,
    public.checkout_paid_processing,
    public.client_followup_intents,
    public.client_followup_series,
    public.complaints,
    public.consultation_checkout_attempts,
    public.consultation_notice_deliveries,
    public.consultation_notice_events,
    public.contact_pricing,
    public.countries,
    public.creator_contact_checks,
    public.creator_contact_notices,
    public.creator_direct_binding_observations,
    public.creator_identity_coverage,
    public.creator_identity_observations,
    public.creator_past_feedback,
    public.creator_registration_channels,
    public.creator_registration_reminders,
    public.creator_social_accounts,
    public.creator_social_prompt_dismissals,
    public.creator_work_cities,
    public.customer_requests,
    public.customer_workflow_deliveries,
    public.financial_active_grounds,
    public.financial_checkouts,
    public.financial_collaborations,
    public.financial_correction_states,
    public.financial_notice_jobs,
    public.financial_payout_states,
    public.financial_wallets,
    public.instagram_discovery_control,
    public.instagram_discovery_profiles,
    public.instagram_offer_checks,
    public.instagram_profile_health,
    public.instagram_profile_notices,
    public.instagram_profile_observations,
    public.instagram_stats,
    public.instagram_verification_codes,
    public.interactions,
    public.item_assignments,
    public.languages,
    public.legacy_financial_cases,
    public.legacy_financial_guards,
    public.manager_applications,
    public.manager_creator_followups,
    public.manager_orders,
    public.messenger_link_active_owner,
    public.messenger_link_active_telegram,
    public.messenger_link_state,
    public.nps_responses,
    public.offer_card_action_events,
    public.offer_channel_attribution,
    public.offer_dispatches,
    public.offer_link_contacts,
    public.offer_link_visits,
    public.order_bank_transfer_receipts,
    public.order_consultations,
    public.order_creator_invite_notices,
    public.order_creator_invite_visits,
    public.order_creator_invites,
    public.order_creator_transfers,
    public.order_dispatch_city_overrides,
    public.order_dispatch_claims,
    public.order_dispatch_controls,
    public.order_dispatch_geography_edits,
    public.order_images,
    public.order_intake_funnel,
    public.order_invite_contact_sharing,
    public.order_items,
    public.order_notice_deliveries,
    public.order_notice_events,
    public.order_review_alerts,
    public.order_review_owners,
    public.order_work_cycles,
    public.order_work_result_notices,
    public.order_work_results,
    public.orders,
    public.outbox_events,
    public.paid_selection_delivery_jobs,
    public.payment_item_allocations,
    public.payments,
    public.payout_requests,
    public.publication_pilot_orders,
    public.publication_results,
    public.support_messages,
    public.telegram_order_exceptions,
    public.telegram_order_summaries,
    public.telegram_order_summary_jobs,
    public.user_referral_pending,
    public.users
TO ugc_runtime;

GRANT DELETE ON
    public.creator_social_accounts,
    public.creator_work_cities,
    public.manager_orders,
    public.order_images,
    public.order_review_owners,
    public.outbox_events,
    public.user_referral_pending
TO ugc_runtime;

GRANT USAGE ON SEQUENCE
    public.campaign_policy_events_version_seq,
    public.campaign_runtime_capacity_sequence_seq,
    public.contact_pricing_bloggers_count_seq,
    public.creator_direct_binding_observations_observation_sequence_seq,
    public.creator_identity_observations_observation_sequence_seq,
    public.creator_past_feedback_id_seq,
    public.financial_movements_append_order_seq,
    public.instagram_discovery_control_singleton_seq
TO ugc_runtime;

-- In particular, fail closed if PUBLIC has unexpected rights, including
-- column grants. No change to PUBLIC or to the migration/backup accounts.
DO $guard$
BEGIN
    IF EXISTS (
        SELECT FROM pg_class c
        WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p')
          AND (
            has_table_privilege('ugc_runtime', c.oid, 'TRUNCATE,TRIGGER')
            OR (c.relname = 'legacy_balance_transfers'
                AND has_any_column_privilege('ugc_runtime', c.oid, 'INSERT'))
            OR (
                (c.relname IN ('referral_income_entries', 'user_referral_bindings')
                 OR EXISTS (
                     SELECT FROM pg_trigger t WHERE t.tgrelid = c.oid
                       AND NOT t.tgisinternal AND t.tgtype & 56 = 56
                 ))
                AND (has_any_column_privilege('ugc_runtime', c.oid, 'UPDATE')
                     OR has_table_privilege('ugc_runtime', c.oid, 'DELETE'))
            )
          )
    ) THEN
        RAISE EXCEPTION 'Unexpected application privileges on protected tables';
    END IF;
END
$guard$;
