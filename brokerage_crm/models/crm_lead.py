import hashlib
import logging
import re

from markupsafe import Markup
from odoo import api, fields, models, tools, _
from odoo.addons.phone_validation.tools import phone_validation
from odoo.exceptions import ValidationError


_logger = logging.getLogger(__name__)


class CrmLead(models.Model):
    _inherit = "crm.lead"

    brokerage_import_created_on = fields.Datetime(
        string="Imported Created On",
        copy=False,
        help=(
            "Import-only source date for historical manual leads. It is copied "
            "to Odoo's Created on audit field only during an Excel import."
        ),
    )

    brokerage_deduplication_key = fields.Char(
        string="API Duplicate Key",
        compute="_compute_brokerage_deduplication_key",
        store=True,
        copy=False,
        index=True,
        readonly=True,
    )

    @api.model
    def _brokerage_build_deduplication_key(
        self,
        customer_name,
        email,
        phone,
        company=None,
    ):
        raw_email = str(email or "").strip()
        normalized_email = (
            tools.email_normalize(raw_email)
            or raw_email.casefold()
        )
        company = company or self.env.company
        country = company.country_id
        formatted_phone = phone_validation.phone_format(
            str(phone or "").strip(),
            country.code if country else False,
            country.phone_code if country else False,
            force_format="E164",
            raise_exception=False,
        )
        normalized_phone = re.sub(r"\D", "", formatted_phone or "")
        if normalized_phone.startswith("00"):
            normalized_phone = normalized_phone[2:]
        if not normalized_email and not normalized_phone:
            return False
        # Use every contact channel supplied by the customer. This supports
        # email-only and phone-only campaigns while keeping a stronger key
        # when both details are available. The customer name is deliberately
        # excluded because spelling changes must not create another lead.
        identity_parts = []
        if normalized_email:
            identity_parts.append("email:%s" % normalized_email)
        if normalized_phone:
            identity_parts.append("phone:%s" % normalized_phone)
        identity = "\x1f".join(identity_parts)
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @api.depends(
        "email_from",
        "phone",
        "company_id",
        "company_id.country_id",
    )
    def _compute_brokerage_deduplication_key(self):
        for lead in self:
            lead.brokerage_deduplication_key = (
                lead._brokerage_build_deduplication_key(
                    lead.contact_name,
                    lead.email_from,
                    lead.phone,
                    lead.company_id,
                )
            )

    @api.model
    def _brokerage_find_duplicate_by_contact(
        self,
        email,
        phone,
        duplicate_key=None,
        exclude_lead=None,
        company=None,
    ):
        """Find an existing lead using the shared API/manual identity rule."""
        lead_model = self.sudo().with_context(active_test=False)
        duplicate_key = duplicate_key or self._brokerage_build_deduplication_key(
            False,
            email,
            phone,
            company,
        )
        if not duplicate_key:
            return lead_model.browse()

        domain = [("brokerage_deduplication_key", "=", duplicate_key)]
        if exclude_lead:
            domain.append(("id", "!=", exclude_lead.id))
        existing = lead_model.search(domain, order="id", limit=1)
        if existing:
            return existing

        # Compatibility fallback for databases where an older stored-key
        # algorithm has not yet been recomputed. This keeps the API and the
        # manual form consistent during rolling deployments.
        normalized_email = tools.email_normalize(str(email or "").strip())
        candidate_domain = []
        if normalized_email:
            candidate_domain.append(("email_normalized", "=", normalized_email))
        else:
            candidate_domain.append(("phone", "!=", False))
        if exclude_lead:
            candidate_domain.append(("id", "!=", exclude_lead.id))
        candidates = lead_model.search(candidate_domain, order="id")
        if normalized_email and not phone:
            return candidates[:1]
        for candidate in candidates:
            candidate_key = candidate._brokerage_build_deduplication_key(
                False,
                candidate.email_from if email else False,
                candidate.phone,
                candidate.company_id,
            )
            if candidate_key == duplicate_key:
                candidate._compute_brokerage_deduplication_key()
                return candidate
        return lead_model.browse()

    @api.onchange("email_from", "phone")
    def _onchange_brokerage_duplicate_contact(self):
        """Warn CRM users before they attempt to save a duplicate lead."""
        if len(self) != 1 or self._origin.id:
            return
        duplicate = self._brokerage_find_duplicate_by_contact(
            self.email_from,
            self.phone,
            company=self.company_id,
        )
        if not duplicate:
            return
        return {
            "warning": {
                "title": _("Duplicate Lead Found"),
                "message": _(
                    "An existing lead already uses these contact details.\n"
                    "Lead: %(lead)s\nSalesperson: %(salesperson)s\n"
                    "Stage: %(stage)s\n\nOpen and continue the existing lead "
                    "instead of creating another one.",
                    lead=duplicate.display_name,
                    salesperson=duplicate.user_id.display_name or _("Unassigned"),
                    stage=duplicate.stage_id.display_name or _("No Stage"),
                ),
            },
        }

    repeat_enquiry_count = fields.Integer(
        string="Repeat Enquiries",
        readonly=True,
        copy=False,
        default=0,
    )
    last_repeat_enquiry_datetime = fields.Datetime(
        string="Last Repeat Enquiry",
        readonly=True,
        copy=False,
    )
    last_repeat_enquiry_source_id = fields.Many2one(
        comodel_name="utm.source",
        string="Last Repeat Enquiry Source",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    last_repeat_enquiry_campaign_id = fields.Many2one(
        comodel_name="utm.campaign",
        string="Last Repeat Enquiry Campaign",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    last_repeat_enquiry_medium_id = fields.Many2one(
        comodel_name="utm.medium",
        string="Last Repeat Enquiry Medium",
        readonly=True,
        copy=False,
        ondelete="set null",
    )

    '''Source and classification fields'''
    lead_status_id = fields.Many2one(
        comodel_name="brokerage.crm.lead.status",
        string="Lead Status",
        tracking=True,
        index=True,
    )

    not_interested_reason = fields.Text(
        string="Not Interested Reason",
        tracking=True,
        copy=False,
        help="Reason entered when the Lead Status is set to Not Interested.",
    )

    is_not_interested_status = fields.Boolean(
        compute="_compute_is_not_interested_status",
    )

    @api.depends("lead_status_id")
    def _compute_is_not_interested_status(self):
        for lead in self:
            lead.is_not_interested_status = (
                lead.lead_status_id.code == "not_interested"
            )

    lead_quality_id = fields.Many2one(
        comodel_name="brokerage.crm.lead.quality",
        string="Lead Quality",
        tracking=True,
        index=True,
    )

    broker_company_id = fields.Many2one(
        comodel_name="res.partner",
        string="Broker Company",
        domain="[('is_company', '=', True)]",
        ondelete="set null",
        tracking=True,
        help=(
            "Select the external broker company connected to this lead, if "
            "applicable. Leave this field empty when no broker is involved."
        ),
    )

    source_category = fields.Selection(
        related="source_id.brokerage_category",
        string="Source Category",
        store=True,
        index=True,
    )

    '''Assignment fields'''
    assignment_type = fields.Selection(
        selection=[
            ("round_robin", "Round Robin"),
            ("manual", "Manual"),
            ("referral", "Referral"),
            ("walk_in", "Walk-in"),
            ("bulk", "Bulk Distribution"),
            ("reassignment", "Reassignment"),
            (
                "not_interested_reassignment",
                "Not Interested Reassignment",
            ),
            ("solo_campaign", "Solo Campaign"),
        ],
        tracking=True,
        index=True,
    )

    campaign_routing_policy_id = fields.Many2one(
        "brokerage.meta.campaign.rule",
        string="Campaign Routing Policy",
        ondelete="set null",
        copy=False,
        tracking=True,
        index=True,
        help="Campaign-specific team pool and independent rotation used for this lead.",
    )
    campaign_routing_phase = fields.Selection(
        [("primary", "Primary Pool"), ("fallback", "Fallback Pool")],
        default="primary",
        readonly=True,
        copy=False,
    )
    campaign_routing_attempted_user_ids = fields.Many2many(
        "res.users",
        "brokerage_campaign_lead_attempted_user_rel",
        "lead_id",
        "user_id",
        string="Campaign Salespeople Tried",
        readonly=True,
        copy=False,
    )
    campaign_routing_exhausted = fields.Boolean(
        string="Campaign Routing Exhausted",
        readonly=True,
        copy=False,
        index=True,
    )

    assigned_datetime = fields.Datetime(
        string="Assigned Date/Time",
        tracking=True,
        readonly=True,
        copy=False,
    )

    sla_cycle_active = fields.Boolean(
        string="SLA Cycle Active",
        default=False,
        readonly=True,
        copy=False,
        index=True,
        help=(
            "Technical flag activated only by a real assignment cycle. "
            "Moving a progressed lead back to Assigned does not reactivate "
            "an old SLA timer."
        ),
    )

    can_recover_last_assignment = fields.Boolean(
        string="Can Recover Last Assignment",
        compute="_compute_can_recover_last_assignment",
    )

    first_contact_datetime = fields.Datetime(
        string="First Contact Date/Time",
        tracking=True,
        readonly=True,
        copy=False,
    )

    last_status_update = fields.Datetime(
        string="Last Status Update",
        readonly=True,
        copy=False,
    )

    last_meaningful_update = fields.Datetime(
        string="Last Meaningful Update",
        readonly=True,
        copy=False,
    )

    not_interested_reassignment_done = fields.Boolean(
        string="Not Interested Reassignment Completed",
        readonly=True,
        copy=False,
        default=False,
        index=True,
    )

    contact_attempt_count = fields.Integer(
        compute="_compute_brokerage_counts",
    )

    meeting_count = fields.Integer(
        compute="_compute_brokerage_counts",
    )

    assignment_history_count = fields.Integer(
        compute="_compute_brokerage_counts",
    )

    brokerage_next_action = fields.Selection(
        selection=[
            ("contact_attempt", "Record Contact Attempt"),
            ("schedule_meeting", "Schedule Meeting"),
            ("complete_meeting", "Complete Meeting"),
        ],
        compute="_compute_brokerage_next_action",
        string="Next Workflow Action",
    )

    # Retained as a non-stored compatibility field so databases upgrading
    # from 19.0.1.14.3 can validate the previous inherited view before that
    # view is replaced later in the same module upgrade. It is intentionally
    # absent from the final form view.
    brokerage_next_step_hint = fields.Char(
        string="Next Workflow Step",
        compute="_compute_brokerage_next_step_hint",
    )

    '''Customer qualification fields'''
    requirement_type = fields.Selection(
        selection=[
            ("investment", "Investment"),
            ("end_use", "End Use"),
            ("both", "Investment and End Use"),
        ],
        string="Legacy Requirement Type",
        tracking=True,
    )

    company_currency_id = fields.Many2one(
        comodel_name="res.currency",
        related="company_id.currency_id",
        string="Company Currency",
        readonly=True,
    )

    budget_from = fields.Monetary(
        currency_field="company_currency_id",
        tracking=True,
    )

    budget_to = fields.Monetary(
        currency_field="company_currency_id",
        tracking=True,
    )

    preferred_location = fields.Char(tracking=True)

    property_category = fields.Selection(
        selection=[
            ("apartment", "Apartment"),
            ("villa", "Villa"),
            ("townhouse", "Townhouse"),
            ("penthouse", "Penthouse"),
            ("plot", "Plot"),
            ("commercial", "Commercial"),
            ("other", "Other"),
        ],
        string="Legacy Property Category",
        tracking=True,
    )

    unit_preference = fields.Char(tracking=True)

    bedroom_count = fields.Selection(
        selection=[
            ("studio", "Studio"),
            ("1", "1 Bedroom"),
            ("2", "2 Bedrooms"),
            ("3", "3 Bedrooms"),
            ("4", "4 Bedrooms"),
            ("5_plus", "5+ Bedrooms"),
        ],
        string="Legacy Bedroom Count",
        tracking=True,
    )

    purchase_timeline = fields.Selection(
        selection=[
            ("immediate", "Immediate"),
            ("one_month", "Within 1 Month"),
            ("three_months", "Within 3 Months"),
            ("six_months", "Within 6 Months"),
            ("later", "More Than 6 Months"),
            ("unknown", "Not Confirmed"),
        ],
        string="Legacy Purchase Timeline",
        tracking=True,
    )

    buyer_type = fields.Selection(
        selection=[
            ("resident", "UAE Resident"),
            ("non_resident", "Non-resident"),
            ("investor", "Investor"),
            ("end_user", "End User"),
        ],
        string="Legacy Buyer Type",
        tracking=True,
    )

    purchase_mode = fields.Selection(
        selection=[
            ("cash", "Cash"),
            ("finance", "Finance"),
            ("undecided", "Not Confirmed"),
        ],
        string="Legacy Purchase Mode",
        tracking=True,
    )

    preferred_developer_id = fields.Many2one(
        comodel_name="brokerage.developer",
        tracking=True,
    )

    preferred_project_id = fields.Many2one(
        comodel_name="brokerage.project",
        tracking=True,
        domain="[('developer_id', '=', preferred_developer_id)]",
    )

    customer_requirement_notes = fields.Text(tracking=True)

    '''Forecast and Hot fields'''
    forecast_remarks = fields.Text(tracking=True)

    final_developer_id = fields.Many2one(
        comodel_name="brokerage.developer",
        tracking=True,
    )

    final_project_id = fields.Many2one(
        comodel_name="brokerage.project",
        tracking=True,
        domain="[('developer_id', '=', final_developer_id)]",
    )

    final_unit_type = fields.Char(tracking=True)

    estimated_property_value = fields.Monetary(
        currency_field="company_currency_id",
        tracking=True,
    )

    expected_booking_date = fields.Date(tracking=True)

    '''KYC fields'''
    kyc_owner_id = fields.Many2one(
        comodel_name="res.users",
        string="KYC Owner",
        domain=[("share", "=", False)],
        tracking=True,
    )

    kyc_status = fields.Selection(
        selection=[
            ("not_started", "Not Started"),
            ("in_progress", "In Progress"),
            ("verified", "Verified"),
            ("rejected", "Rejected"),
        ],
        string="KYC Status",
        default="not_started",
        required=True,
        tracking=True,
        index=True,
    )

    kyc_identity_type = fields.Selection(
        selection=[
            ("passport", "Passport"),
            ("emirates_id", "Emirates ID"),
            ("national_id", "National ID"),
            ("trade_license", "Trade License"),
            ("other", "Other Identification"),
        ],
        string="Identity Document Type",
        tracking=True,
    )

    kyc_identity_number = fields.Char(
        string="Identity Document Number",
        tracking=True,
        copy=False,
    )

    kyc_identity_expiry_date = fields.Date(
        string="Identity Document Expiry",
        tracking=True,
        copy=False,
    )

    kyc_nationality_id = fields.Many2one(
        comodel_name="res.country",
        string="Country / Nationality",
        tracking=True,
    )

    kyc_source_of_funds = fields.Selection(
        selection=[
            ("salary", "Salary / Employment Income"),
            ("business", "Business Income"),
            ("investment", "Investment Income"),
            ("savings", "Savings"),
            ("inheritance", "Inheritance"),
            ("other", "Other"),
        ],
        string="Source of Funds",
        tracking=True,
    )

    kyc_document_ids = fields.Many2many(
        comodel_name="ir.attachment",
        relation="crm_lead_kyc_attachment_rel",
        column1="lead_id",
        column2="attachment_id",
        string="KYC Documents",
        copy=False,
    )

    kyc_notes = fields.Text(
        string="KYC Verification Notes",
        tracking=True,
    )

    kyc_verified_by_id = fields.Many2one(
        comodel_name="res.users",
        string="Verified By",
        readonly=True,
        copy=False,
        tracking=True,
    )

    kyc_verified_datetime = fields.Datetime(
        string="Verified Date/Time",
        readonly=True,
        copy=False,
        tracking=True,
    )

    '''Booking and documentation fields'''
    booking_unit_reference = fields.Char(
        string="Unit / Property Reference",
        tracking=True,
    )

    booking_amount = fields.Monetary(
        string="Booking Amount",
        currency_field="company_currency_id",
        tracking=True,
    )

    booking_date = fields.Date(
        string="Booking Date",
        tracking=True,
    )

    booking_payment_method_id = fields.Many2one(
        comodel_name="brokerage.crm.booking.payment.method",
        string="Payment Method",
        tracking=True,
    )

    booking_documentation_status_id = fields.Many2one(
        comodel_name="brokerage.crm.booking.documentation.status",
        string="Documentation Status",
        default=lambda self: self.env.ref(
            "brokerage_crm.booking_documentation_status_pending",
            raise_if_not_found=False,
        ),
        tracking=True,
    )

    booking_documentation_owner_id = fields.Many2one(
        comodel_name="res.users",
        string="Documentation Owner",
        domain=[("share", "=", False)],
        tracking=True,
    )

    booking_document_ids = fields.Many2many(
        comodel_name="ir.attachment",
        relation="crm_lead_booking_attachment_rel",
        column1="lead_id",
        column2="attachment_id",
        string="Booking Documents",
        copy=False,
    )

    booking_notes = fields.Text(
        string="Booking / Documentation Notes",
        tracking=True,
    )

    booking_documentation_completed_by_id = fields.Many2one(
        comodel_name="res.users",
        string="Documentation Completed By",
        readonly=True,
        copy=False,
        tracking=True,
    )

    booking_documentation_completed_datetime = fields.Datetime(
        string="Documentation Completed Date/Time",
        readonly=True,
        copy=False,
        tracking=True,
    )

    '''Related Records'''
    contact_attempt_ids = fields.One2many(
        comodel_name="brokerage.crm.contact.attempt",
        inverse_name="lead_id",
    )

    brokerage_meeting_ids = fields.One2many(
        comodel_name="brokerage.crm.meeting",
        inverse_name="lead_id",
    )

    assignment_history_ids = fields.One2many(
        comodel_name="brokerage.crm.assignment.history",
        inverse_name="lead_id",
    )

    _brokerage_assignment_snapshot_fields = (
        "user_id",
        "team_id",
        "stage_id",
        "assignment_type",
        "assigned_datetime",
        "sla_cycle_active",
        "first_contact_datetime",
        "last_status_update",
        "last_meaningful_update",
        "lead_status_id",
        "forecast_remarks",
        "final_developer_id",
        "final_project_id",
        "final_unit_type",
        "estimated_property_value",
        "expected_booking_date",
        "not_interested_reassignment_done",
    )

    @api.model
    def load(self, fields, data):
        """Filter manual duplicates before Odoo builds import result rows."""
        if not self.env.context.get("import_file"):
            return super().load(fields, data)
        field_index = {name: index for index, name in enumerate(fields)}
        assignment_index = field_index.get("assignment_type")
        if assignment_index is None:
            return super().load(fields, data)
        # Build the identity keys first, then look up existing leads in
        # batches.  Searching once per import row makes the synchronous Odoo
        # import request time out on larger spreadsheets.
        manual_rows = []
        filtered_data = []
        seen_keys = set()
        candidate_keys = set()
        for row in data:
            assignment = str(row[assignment_index] or "").strip().lower()
            if assignment not in ("manual", ""):
                filtered_data.append(row)
                continue
            email = row[field_index["email_from"]] if "email_from" in field_index else (
                row[field_index["email"]] if "email" in field_index else ""
            )
            phone = row[field_index["phone"]] if "phone" in field_index else ""
            name = row[field_index["contact_name"]] if "contact_name" in field_index else (
                row[field_index["name"]] if "name" in field_index else ""
            )
            duplicate_key = self._brokerage_build_deduplication_key(
                name, email, phone, self.env.company,
            )
            if not duplicate_key:
                _logger.warning("Skipping manual import row without valid phone/email: %s", name)
                continue
            if duplicate_key in seen_keys:
                _logger.info("Skipping duplicate manual import row: %s", name)
                continue
            seen_keys.add(duplicate_key)
            manual_rows.append((row, duplicate_key, name))
            candidate_keys.add(duplicate_key)

        existing_keys = set()
        lead_model = self.sudo().with_context(active_test=False)
        candidate_keys = list(candidate_keys)
        for offset in range(0, len(candidate_keys), 1000):
            batch_keys = candidate_keys[offset:offset + 1000]
            # Keep the same transaction-level serialization used by normal
            # creates, but acquire the locks once per import batch.
            self.env.cr.execute(
                """
                    SELECT pg_advisory_xact_lock(hashtext(identity_key))
                      FROM unnest(%s::text[]) AS keys(identity_key)
                """,
                [batch_keys],
            )
            existing_keys.update(
                lead_model.search(
                    [("brokerage_deduplication_key", "in", batch_keys)]
                ).mapped("brokerage_deduplication_key")
            )

        for row, duplicate_key, name in manual_rows:
            if duplicate_key in existing_keys:
                _logger.info("Skipping duplicate manual import row: %s", name)
                continue
            filtered_data.append(row)
        # The batch has already been checked against stored identity keys and
        # de-duplicated in memory. Mark this specific import call so create()
        # does not repeat one advisory-lock/search pair for every row.
        return super(
            CrmLead,
            self.with_context(brokerage_bulk_prefiltered=True),
        ).load(fields, filtered_data)

    @api.model_create_multi
    def create(self, vals_list):
        # The standard ``create_date`` audit field is hidden by Odoo's import
        # mapper because it is readonly.  ``brokerage_import_created_on`` is
        # the writable Excel column; it is copied only for manual imports.
        import_file = self.env.context.get("import_file")
        bulk_prefiltered = self.env.context.get(
            "brokerage_bulk_prefiltered"
        )
        round_robin_flags = []
        explicit_team_flags = []
        campaign_policy_ids = []
        manual_crm_creation = self.env.context.get("default_type") in (
            "lead", "opportunity"
        )
        batch_contact_keys = set()
        imported_created_dates = []
        for vals in vals_list:
            imported_created_on = vals.get("brokerage_import_created_on")
            if (
                import_file
                and vals.get("assignment_type") == "manual"
                and imported_created_on
            ):
                vals["create_date"] = imported_created_on
            else:
                # Never allow an API, Meta, round-robin, or ordinary create to
                # override Odoo's real creation timestamp.
                vals.pop("create_date", None)
                if not import_file or vals.get("assignment_type") != "manual":
                    vals.pop("brokerage_import_created_on", None)
            # CRM screens and imports opened from CRM carry default_type.
            # Validate those human-facing creation routes on the server too,
            # while leaving low-level internal Odoo jobs able to create an
            # incomplete draft that can be enriched later. The public API has
            # the same rule in its controller before it reaches the ORM.
            bulk_manual_import = (
                import_file and vals.get("assignment_type") == "manual"
            )
            if manual_crm_creation or bulk_manual_import:
                partner = self.env["res.partner"].browse(
                    vals.get("partner_id")
                ).exists()
                email = vals.get("email_from") or partner.email
                phone = vals.get("phone") or partner.phone
                if not (email or phone):
                    if bulk_manual_import:
                        vals["_brokerage_skip_bulk_duplicate"] = True
                        _logger.warning(
                            "Skipping manual bulk lead without phone or email: %s",
                            vals.get("contact_name") or vals.get("name"),
                        )
                        continue
                    raise ValidationError(_(
                        "Enter at least one customer contact detail: Phone "
                        "or Email."
                    ))
                company = self.env["res.company"].browse(
                    vals.get("company_id")
                ).exists() or self.env.company
                duplicate_key = self._brokerage_build_deduplication_key(
                    vals.get("contact_name") or vals.get("name"),
                    email,
                    phone,
                    company,
                )
                # Invalid phone values can normalize to an empty identity even
                # when the source cell is not blank. Never pass False to
                # PostgreSQL's text-only hashtext() function.
                if not duplicate_key:
                    if bulk_manual_import:
                        vals["_brokerage_skip_bulk_duplicate"] = True
                        _logger.warning(
                            "Skipping manual bulk lead with no valid phone/email: %s",
                            vals.get("contact_name") or vals.get("name"),
                        )
                        continue
                    raise ValidationError(_(
                        "Enter a valid phone number or email address."
                    ))
                # The import load() path performs one batched duplicate
                # lookup before create(). Keep the lock/search safety check
                # for ordinary/API/form creates, but do not repeat it for
                # every row of an already validated import batch.
                duplicate = False
                if not (bulk_manual_import and bulk_prefiltered):
                    self.env.cr.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        [duplicate_key],
                    )
                    duplicate = self._brokerage_find_duplicate_by_contact(
                        email,
                        phone,
                        duplicate_key=duplicate_key,
                        company=company,
                    )
                if duplicate or duplicate_key in batch_contact_keys:
                    if import_file and vals.get("assignment_type") == "manual":
                        vals["_brokerage_skip_bulk_duplicate"] = True
                        _logger.info(
                            "Skipping duplicate manual lead during bulk import: %s",
                            vals.get("contact_name") or vals.get("name"),
                        )
                        continue
                    if duplicate:
                        detail = _(
                            "Existing lead: %(lead)s\nSalesperson: "
                            "%(salesperson)s\nStage: %(stage)s",
                            lead=duplicate.display_name,
                            salesperson=(
                                duplicate.user_id.display_name
                                or _("Unassigned")
                            ),
                            stage=(
                                duplicate.stage_id.display_name
                                or _("No Stage")
                            ),
                        )
                    else:
                        detail = _(
                            "The same contact details were entered more than "
                            "once in this creation batch."
                        )
                    raise ValidationError(_(
                        "A lead already exists for this phone/email.\n\n"
                        "%(detail)s\n\nOpen and continue the existing lead "
                        "instead of creating another record.",
                        detail=detail,
                    ))
                batch_contact_keys.add(duplicate_key)
            if vals.get("kyc_status") == "verified":
                vals.setdefault("kyc_verified_by_id", self.env.user.id)
                vals.setdefault(
                    "kyc_verified_datetime",
                    fields.Datetime.now(),
                )
            documentation_status = self.env[
                "brokerage.crm.booking.documentation.status"
            ].browse(vals.get("booking_documentation_status_id"))
            if documentation_status.allows_closing:
                vals.setdefault(
                    "booking_documentation_completed_by_id",
                    self.env.user.id,
                )
                vals.setdefault(
                    "booking_documentation_completed_datetime",
                    fields.Datetime.now(),
                )
            policy = self.env["brokerage.meta.campaign.rule"].browse(
                vals.get("campaign_routing_policy_id")
            ).exists()
            if not policy and vals.get("campaign_id"):
                policy = self.env[
                    "brokerage.meta.campaign.rule"
                ].policy_for_utm_campaign(
                    self.env["utm.campaign"].browse(vals["campaign_id"]),
                    self.env["res.company"].browse(vals.get("company_id")) or self.env.company,
                )
            if policy:
                vals["campaign_routing_policy_id"] = policy.id
                if vals.get("assignment_type") == "round_robin" and policy.routing_mode == "manual":
                    vals["assignment_type"] = "manual"
                    vals["user_id"] = False
                    vals["team_id"] = False
                    if not vals.get("stage_id"):
                        new_stage = self.env["crm.stage"].sudo().search([
                            ("brokerage_code", "=", "new"),
                        ], order="sequence, id", limit=1)
                        if not new_stage:
                            raise ValidationError(_(
                                "Configure a New Lead CRM stage before using a Manual campaign policy."
                            ))
                        vals["stage_id"] = new_stage.id
            use_round_robin = vals.get("assignment_type") == "round_robin"
            campaign_policy_ids.append(policy.id if use_round_robin and policy else False)
            round_robin_flags.append(use_round_robin and not policy)
            explicit_team_flags.append(bool(vals.get("team_id")))
            if vals.get("user_id"):
                vals.setdefault("assigned_datetime", fields.Datetime.now())
            imported_created_dates.append(
                imported_created_on if bulk_manual_import else False
            )

        vals_list = [
            vals for vals in vals_list
            if not vals.pop("_brokerage_skip_bulk_duplicate", False)
        ]
        leads = super().create(vals_list)
        if import_file:
            self._brokerage_apply_imported_created_dates(
                zip(leads, imported_created_dates)
            )
        for lead, use_round_robin, has_explicit_team, policy_id in zip(
            leads,
            round_robin_flags,
            explicit_team_flags,
            campaign_policy_ids,
        ):
            if policy_id:
                self.env["brokerage.meta.campaign.rule"].browse(
                    policy_id
                ).sudo().assign_initial(
                    lead.sudo(), reason=_("Campaign Round Robin assignment")
                )
            elif use_round_robin:
                lead.with_context(
                    force_global_round_robin=not has_explicit_team
                )._apply_round_robin_assignment()
            elif lead.user_id:
                # Evaluate the saved record, not only the incoming payload.
                # Odoo may supply the salesperson through default_get,
                # action context, the logged-in user or a Sales Team default,
                # in which case user_id is absent from the original vals.
                lead._move_new_lead_to_assigned_if_owned()
                lead._record_direct_assignment(False, lead.user_id)
        return leads

    def write(self, vals):
        closing_as_lost = vals.get("active") is False
        if closing_as_lost:
            vals = dict(vals)
            vals["sla_cycle_active"] = False
        # A direct status change from the lead form to Not Interested must
        # include a reason and move the lead to the matching CRM stage. Keep
        # workflow actions, imports, and all other statuses unchanged.
        direct_not_interested_reason = False
        if (
            not self.env.context.get("brokerage_workflow_action")
            and not self.env.context.get("import_file")
            and len(self) == 1
            and vals.get("lead_status_id")
            and "stage_id" not in vals
        ):
            if not self.active:
                raise ValidationError(_(
                    "This Lost lead cannot receive a new status update. "
                    "Reopen it first if it should be worked again."
                ))
            selected_status = self.env[
                "brokerage.crm.lead.status"
            ].browse(vals["lead_status_id"]).exists()
            if selected_status.code == "not_interested":
                reason = vals.get(
                    "not_interested_reason",
                    self.not_interested_reason,
                ) or self.not_interested_reason
                if not (reason or "").strip():
                    raise ValidationError(_(
                        "Enter a reason before setting the Lead Status to "
                        "Not Interested."
                    ))
                target_stage = self._find_brokerage_stage("not_interested")
                if not target_stage:
                    raise ValidationError(_(
                        "Configure a Not Interested CRM stage before using "
                        "this lead status."
                    ))
                direct_not_interested_reason = (reason or "").strip()
                vals = dict(
                    vals,
                    stage_id=target_stage.id,
                    last_status_update=fields.Datetime.now(),
                    last_meaningful_update=fields.Datetime.now(),
                )

        # Odoo's import wizard may update an existing lead during a re-import.
        # Keep the standard audit field untouched for every other write, and
        # apply an imported historical date only to rows that remain Manual.
        imported_create_date = False
        import_file = self.env.context.get("import_file")
        imported_assignment_type = vals.get("assignment_type")
        if import_file and (
            vals.get("brokerage_import_created_on") or vals.get("create_date")
        ):
            imported_create_date = (
                vals.get("brokerage_import_created_on") or vals.get("create_date")
            )
            vals = dict(vals)
            vals.pop("create_date", None)
            vals.pop("brokerage_import_created_on", None)
            if imported_assignment_type not in (None, "manual"):
                imported_create_date = False
        if "kyc_status" in vals:
            vals = dict(vals)
            if vals.get("kyc_status") == "verified":
                vals.setdefault("kyc_verified_by_id", self.env.user.id)
                vals.setdefault(
                    "kyc_verified_datetime",
                    fields.Datetime.now(),
                )
            else:
                vals["kyc_verified_by_id"] = False
                vals["kyc_verified_datetime"] = False
        if "booking_documentation_status_id" in vals:
            vals = dict(vals)
            documentation_status = self.env[
                "brokerage.crm.booking.documentation.status"
            ].browse(vals.get("booking_documentation_status_id"))
            if documentation_status.allows_closing:
                vals.setdefault(
                    "booking_documentation_completed_by_id",
                    self.env.user.id,
                )
                vals.setdefault(
                    "booking_documentation_completed_datetime",
                    fields.Datetime.now(),
                )
            else:
                vals["booking_documentation_completed_by_id"] = False
                vals["booking_documentation_completed_datetime"] = False
        previous = {
            lead.id: (
                lead.user_id,
                lead.team_id,
                lead.assignment_type,
                lead._brokerage_assignment_snapshot(),
            )
            for lead in self
        }
        stage = self.env["crm.stage"].browse(vals.get("stage_id"))
        if stage and not self.env.context.get("brokerage_workflow_action"):
            for lead in self:
                lead._validate_brokerage_stage_move(stage)

        if stage and self._stage_code(stage) != "assigned":
            vals = dict(vals)
            vals["sla_cycle_active"] = False

        trigger_round_robin = (
            vals.get("assignment_type") == "round_robin"
            and not self.env.context.get("skip_round_robin")
        )
        campaign_policies = {}
        if trigger_round_robin:
            for lead in self:
                policy = lead.campaign_routing_policy_id
                if not policy:
                    campaign = self.env["utm.campaign"].browse(
                        vals.get("campaign_id")
                    ).exists() or lead.campaign_id
                    policy = self.env[
                        "brokerage.meta.campaign.rule"
                    ].policy_for_utm_campaign(campaign, lead.company_id)
                campaign_policies[lead.id] = policy
            if any(policy.routing_mode == "manual" for policy in campaign_policies.values() if policy):
                if len(self) != 1:
                    raise ValidationError(_("Update campaign assignment mode one lead at a time."))
                vals = dict(vals, assignment_type="manual")
                trigger_round_robin = False
        if trigger_round_robin:
            # Let the requested type be stored, then assign atomically using the
            # configured queue. Any user_id supplied in the same write is ignored.
            vals = dict(vals)
            vals.pop("user_id", None)

        result = super().write(vals)

        if closing_as_lost:
            self._stop_brokerage_workflows_on_loss()

        # Reuse the existing Not Interested reassignment paths after the
        # status/stage write. The reassignment methods reset the new cycle's
        # status to Assigned when a recipient is found, exactly as the contact
        # attempt workflow does. No contact-attempt record is created here.
        # Not Interested reassignment is part of the Round Robin workflow
        # only. Manual/imported leads remain with their current owner/team;
        # their status, reason, and audit updates above are still preserved.
        if (
            direct_not_interested_reason
            and self.assignment_type == "round_robin"
        ):
            lead = self
            reassigned_user = False
            if lead.campaign_routing_policy_id:
                reassigned_user = lead.campaign_routing_policy_id.sudo(
                ).reassign_not_interested_once(
                    lead.sudo(),
                    reason=direct_not_interested_reason,
                )
            elif not lead.team_id.brokerage_solo_campaign:
                try:
                    reassigned_user = self.env[
                        "brokerage.crm.round.robin"
                    ].assign_lead_not_interested_once(
                        lead,
                        reason=direct_not_interested_reason,
                    )
                except ValidationError as error:
                    # No eligible recipient is a valid terminal outcome for
                    # the direct status path: the lead already has its
                    # Not Interested stage. Preserve other configuration
                    # errors so they remain visible to the user.
                    if "No eligible salesperson is available" not in str(error):
                        raise

        if imported_create_date:
            manual_leads = self.filtered(
                lambda lead: lead.assignment_type == "manual"
            )
            self._brokerage_apply_imported_created_dates(
                ((lead, imported_create_date) for lead in manual_leads)
            )

        if stage and self._stage_code(stage) in (
            "to_be_contacted", "contact_attempted", "contacted", "not_interested"
        ):
            self._clear_open_brokerage_sla_activities()

        if trigger_round_robin:
            for lead in self:
                policy = campaign_policies.get(lead.id)
                if policy:
                    lead.with_context(skip_round_robin=True).write({
                        "campaign_routing_policy_id": policy.id,
                        "campaign_routing_phase": "primary",
                        "campaign_routing_attempted_user_ids": [(5, 0, 0)],
                        "campaign_routing_exhausted": False,
                    })
                    policy.sudo().assign_initial(
                        lead.sudo(), reason=_("Campaign Round Robin assignment")
                    )
                else:
                    lead._apply_round_robin_assignment()
            return result

        if "user_id" in vals and not self.env.context.get("skip_assignment_history"):
            now = fields.Datetime.now()
            for lead in self:
                old_user, old_team, old_type, old_snapshot = previous[lead.id]
                if lead.user_id != old_user:
                    lead.with_context(skip_assignment_history=True).write({
                        "assigned_datetime": now if lead.user_id else False,
                        "first_contact_datetime": False,
                        "last_meaningful_update": now if lead.user_id else False,
                    })
                    if lead.user_id:
                        lead._move_new_lead_to_assigned_if_owned()
                        lead._record_direct_assignment(
                            old_user,
                            lead.user_id,
                            old_team,
                            before_snapshot=old_snapshot,
                        )
        return result

    def _brokerage_apply_imported_created_dates(self, lead_dates):
        """Set historical audit dates for the explicitly guarded import path.

        Odoo deliberately strips ``create_date`` from ORM create/write values
        because it is a log-access field.  This helper is therefore the only
        controlled database update for it, and callers invoke it only from an
        Excel import context after confirming the lead is Manual.
        """
        updates = [
            (created_on, lead.id)
            for lead, created_on in lead_dates
            if lead and lead.id and lead.assignment_type == "manual" and created_on
        ]
        for created_on, lead_id in updates:
            self.env.cr.execute(
                "UPDATE crm_lead SET create_date = %s WHERE id = %s",
                (created_on, lead_id),
            )
        if updates:
            self.browse([lead_id for _created_on, lead_id in updates]).invalidate_recordset(
                ["create_date"]
            )

    def _move_new_lead_to_assigned_if_owned(self):
        """Move only salesperson-owned New Leads into Assigned.

        This intentionally does not start an SLA cycle.  SLA automation is
        still limited to Round Robin and the supported reassignment types.
        Leads that have already progressed beyond New Lead are never moved.
        """
        assigned_status = self.env[
            "brokerage.crm.lead.status"
        ].sudo().search([("code", "=", "assigned")], limit=1)
        for lead in self:
            if (
                not lead.user_id
                or not lead.active
                or lead.won_status != "pending"
                or lead.lead_status_id.is_invalid
                or self._stage_code(lead.stage_id) != "new"
            ):
                continue
            assigned_stage = lead._find_brokerage_stage(
                "assigned", team=lead.team_id
            )
            if not assigned_stage:
                _logger.warning(
                    "Lead %s remains in New Lead because no compatible "
                    "Assigned stage is configured for team %s.",
                    lead.id,
                    lead.team_id.display_name or "Unassigned",
                )
                continue
            super(CrmLead, lead.with_context(
                skip_assignment_history=True,
                skip_round_robin=True,
                brokerage_workflow_action=True,
            )).write({
                "stage_id": assigned_stage.id,
                "lead_status_id": assigned_status.id or False,
                "sla_cycle_active": False,
            })

    def _record_direct_assignment(
        self,
        previous_user,
        new_user,
        previous_team=False,
        before_snapshot=False,
    ):
        self.ensure_one()
        if not self.team_id:
            return
        # Assignment history is an immutable system audit trail. Operational
        # users may read it but must not receive direct create permission;
        # elevate only this system-generated record and preserve the real
        # actor explicitly in assigned_by_id.
        self.env["brokerage.crm.assignment.history"].sudo().create({
            "lead_id": self.id,
            "source_id": self.source_id.id or False,
            "previous_user_id": previous_user.id if previous_user else False,
            "new_user_id": new_user.id,
            "previous_team_id": previous_team.id if previous_team else False,
            "new_team_id": self.team_id.id or False,
            "assignment_type": self.assignment_type or "manual",
            "assigned_datetime": self.assigned_datetime or fields.Datetime.now(),
            "assigned_by_id": self.env.user.id,
            "reason": _("Direct assignment"),
            "previous_stage_id": (
                before_snapshot.get("stage_id")
                if before_snapshot
                else False
            ),
            "new_stage_id": self.stage_id.id or False,
            "before_snapshot": before_snapshot or False,
            "after_snapshot": self._brokerage_assignment_snapshot(),
        })
        # Bulk historical/manual imports must not create one WhatsApp message
        # per imported lead. Native Odoo imports provide ``import_file``;
        # external bulk loaders can opt into the explicit context flag.
        # Ordinary manual assignments retain the normal notification behavior.
        if (
            self.assignment_type == "manual"
            and (
                self.env.context.get("import_file")
                or self.env.context.get("bulk_manual_import")
            )
        ):
            return
        self._queue_brokerage_whatsapp_assignment(
            new_user,
            _("Direct assignment"),
        )

    def _queue_brokerage_whatsapp_assignment(self, user, reason=None):
        self.ensure_one()
        if self.assignment_type == "manual":
            return self.env["brokerage.whatsapp.notification"]
        if not user:
            return self.env["brokerage.whatsapp.notification"]
        try:
            return self.env[
                "brokerage.whatsapp.notification"
            ].sudo().queue_assignment(
                self.sudo(),
                user.sudo(),
                reason=reason,
            )
        except Exception:
            _logger.exception(
                "Could not queue assignment WhatsApp for CRM lead %s",
                self.id,
            )
            return self.env["brokerage.whatsapp.notification"]

    def _queue_brokerage_whatsapp_sla(
        self,
        user,
        event_type,
        minutes,
        rule,
        assignment_datetime,
    ):
        self.ensure_one()
        if not user:
            return self.env["brokerage.whatsapp.notification"]
        try:
            return self.env[
                "brokerage.whatsapp.notification"
            ].sudo().queue_sla(
                self.sudo(),
                user.sudo(),
                event_type,
                minutes,
                rule.sudo(),
                assignment_datetime,
            )
        except Exception:
            _logger.exception(
                "Could not queue SLA WhatsApp for CRM lead %s event %s",
                self.id,
                event_type,
            )
            return self.env["brokerage.whatsapp.notification"]

    def _queue_brokerage_email_sla(self, sla_log, user, minutes):
        self.ensure_one()
        if not sla_log or not user:
            return self.env["brokerage.crm.email.notification"]
        try:
            return self.env[
                "brokerage.crm.email.notification"
            ].sudo().queue_sla(
                sla_log.sudo(),
                user.sudo(),
                minutes,
            )
        except Exception:
            # SLA processing must continue even when an email cannot queue.
            _logger.exception(
                "Could not queue SLA email for CRM lead %s event %s",
                self.id,
                sla_log.event_type,
            )
            return self.env["brokerage.crm.email.notification"]

    def _brokerage_repeat_enquiry_recipient(self):
        self.ensure_one()
        candidates = self.user_id | self.team_id.user_id
        return candidates.filtered(
            lambda user: user.active and not user.share
        )[:1]

    def _brokerage_previous_owner_is_eligible(self):
        """Return whether the current owner can receive a reopened enquiry."""
        self.ensure_one()
        user = self.user_id
        team = self.team_id
        if (
            not user
            or not team
            or not user.active
            or user.share
            or not user.available_for_crm_assignment
        ):
            return False
        if team.brokerage_solo_campaign:
            return user in team.sudo()._brokerage_solo_agents()
        rule = self.env["brokerage.crm.round.robin"].sudo().search([
            ("team_id", "=", team.id),
            ("active", "=", True),
        ], limit=1)
        return bool(rule and user in rule._get_eligible_users())

    def _notify_brokerage_repeat_enquiry(self, user, event_number, action):
        """Notify one responsible user without changing the assignment."""
        self.ensure_one()
        if not user or not user.active or user.share:
            return False
        label = _("Repeat CRM Enquiry")
        action_text = {
            "active_duplicate": _(
                ""            ),
            "manual_review": _(
                "Automatic reopening was blocked. Please review the "
                "existing lead manually."
            ),
            "reopened_manual": _(
                "The lead was reopened for manual assignment."
            ),
        }.get(action, _("Please review the repeat enquiry."))
        self.message_notify(
            partner_ids=user.partner_id.ids,
            author_id=self.env.user.partner_id.id,
            body=Markup(
                "<p><b>%(heading)s</b></p>"
                "<p>%(lead_label)s: %(lead)s<br/>"
                "%(customer_label)s: %(customer)s<br/>"
                "%(instruction)s</p>"
            ) % {
                "heading": label,
                "lead_label": _("Lead"),
                "lead": self.display_name,
                "customer_label": _("Customer"),
                "customer": self.contact_name or self.partner_name or "-",
                "instruction": action_text,
            },
            subject="%s: %s" % (label, self.display_name),
            model_description=_("CRM Lead"),
            force_record_name=self.display_name,
            notify_skip_followers=True,
            skip_existing=True,
        )
        event_key = "repeat-enquiry:%s:%s:%s" % (
            self.id,
            event_number,
            user.id,
        )
        try:
            self.env["brokerage.whatsapp.notification"].sudo().queue_repeat_enquiry(
                self.sudo(), user.sudo(), event_key, action_text
            )
        except Exception:
            _logger.exception(
                "Could not queue repeat-enquiry WhatsApp for lead %s",
                self.id,
            )
        try:
            self.env["brokerage.crm.email.notification"].sudo().queue_repeat_enquiry(
                self.sudo(), user.sudo(), event_key, action_text
            )
        except Exception:
            _logger.exception(
                "Could not queue repeat-enquiry email for lead %s",
                self.id,
            )
        return True

    def _brokerage_record_repeat_enquiry(
        self,
        source,
        campaign,
        medium,
        incoming_name,
        incoming_email,
        incoming_phone,
        requested_assignment_type,
        action,
        previous_stage,
        previous_user,
        previous_team,
    ):
        self.ensure_one()
        now = fields.Datetime.now()
        event_number = self.repeat_enquiry_count + 1
        self.with_context(
            skip_assignment_history=True,
            skip_round_robin=True,
            brokerage_workflow_action=True,
        ).write({
            "repeat_enquiry_count": event_number,
            "last_repeat_enquiry_datetime": now,
            "last_repeat_enquiry_source_id": source.id or False,
            "last_repeat_enquiry_campaign_id": campaign.id or False,
            "last_repeat_enquiry_medium_id": medium.id or False,
        })
        action_labels = {
            "active_duplicate": _("Kept with the existing owner and stage"),
            "reopened_previous_user": _("Reopened for the previous eligible salesperson"),
            "reopened_round_robin": _("Reopened through the normal Round Robin"),
            "reopened_manual": _("Reopened for manual assignment"),
            "manual_review": _("Held for manual review"),
        }
        self.message_post(
            body=Markup(
                "<p><b>%(title)s</b></p>"
                "<p>%(received)s: %(date)s<br/>"
                "%(incoming_customer)s: %(customer)s<br/>"
                "%(incoming_email_label)s: %(email)s<br/>"
                "%(incoming_phone_label)s: %(phone)s<br/>"
                "%(source_label)s: %(source)s<br/>"
                "%(campaign_label)s: %(campaign)s<br/>"
                "%(medium_label)s: %(medium)s<br/>"
                "%(requested_type)s: %(assignment_type)s<br/>"
                "%(previous_owner)s: %(user)s / %(team)s / %(stage)s<br/>"
                "%(result_label)s: %(result)s</p>"
            ) % {
                "title": _("Repeat enquiry received"),
                "received": _("Received"),
                "date": fields.Datetime.to_string(now),
                "incoming_customer": _("Incoming customer name"),
                "customer": incoming_name or "-",
                "incoming_email_label": _("Incoming email"),
                "email": incoming_email or "-",
                "incoming_phone_label": _("Incoming phone"),
                "phone": incoming_phone or "-",
                "source_label": _("Incoming source"),
                "source": source.display_name or "-",
                "campaign_label": _("Incoming campaign"),
                "campaign": campaign.display_name or "-",
                "medium_label": _("Incoming medium"),
                "medium": medium.display_name or "-",
                "requested_type": _("Requested assignment type"),
                "assignment_type": requested_assignment_type,
                "previous_owner": _("Previous owner context"),
                "user": previous_user.display_name or "-",
                "team": previous_team.display_name or "-",
                "stage": previous_stage.display_name or "-",
                "result_label": _("Result"),
                "result": action_labels[action],
            },
            subtype_xmlid="mail.mt_note",
        )
        return event_number

    def _brokerage_reopen_for_previous_owner(
        self, source, campaign, medium, requested_assignment_type,
        campaign_policy=False,
    ):
        self.ensure_one()
        previous_user = self.user_id
        previous_team = self.team_id
        before_snapshot = self._brokerage_assignment_snapshot()
        assigned_stage = self._find_brokerage_stage(
            "assigned", team=previous_team
        )
        if not assigned_stage:
            raise ValidationError(_(
                "Configure an Assigned CRM stage for Sales Team %s."
            ) % previous_team.display_name)
        now = fields.Datetime.now()
        history_type = (
            "reassignment"
            if requested_assignment_type == "round_robin"
            else "manual"
        )
        values = {
            "active": True,
            "lost_reason_id": False,
            "source_id": source.id,
            "campaign_id": campaign.id or False,
            "medium_id": medium.id or False,
            "stage_id": assigned_stage.id,
            "user_id": previous_user.id,
            "team_id": previous_team.id,
            "not_interested_reassignment_done": False,
        }
        if campaign_policy:
            values.update({
                "campaign_routing_policy_id": campaign_policy.id,
                "campaign_routing_phase": "primary",
                "campaign_routing_attempted_user_ids": [(6, 0, [previous_user.id])],
                "campaign_routing_exhausted": False,
            })
        values.update(
            self._prepare_brokerage_assignment_cycle_values(history_type, now)
        )
        if requested_assignment_type != "round_robin":
            values["sla_cycle_active"] = False
        self._clear_open_brokerage_sla_activities()
        self.with_context(
            skip_assignment_history=True,
            skip_round_robin=True,
            brokerage_workflow_action=True,
        ).write(values)
        reason = _("Repeat enquiry reopened for the previous salesperson")
        self.env["brokerage.crm.assignment.history"].sudo().create({
            "lead_id": self.id,
            "source_id": source.id,
            "previous_user_id": previous_user.id,
            "new_user_id": previous_user.id,
            "previous_team_id": previous_team.id,
            "new_team_id": previous_team.id,
            "assignment_type": history_type,
            "assigned_datetime": now,
            "assigned_by_id": self.env.user.id,
            "reason": reason,
            "previous_stage_id": before_snapshot.get("stage_id") or False,
            "new_stage_id": self.stage_id.id,
            "before_snapshot": before_snapshot,
            "after_snapshot": self._brokerage_assignment_snapshot(),
        })
        self._queue_brokerage_whatsapp_assignment(previous_user, reason)
        return "reopened_previous_user"

    def _brokerage_handle_duplicate_enquiry(
        self,
        source,
        campaign,
        medium,
        incoming_name,
        incoming_email,
        incoming_phone,
        requested_assignment_type,
        campaign_policy=False,
    ):
        """Apply the approved active/closed duplicate-enquiry workflows."""
        self.ensure_one()
        lead = self.sudo()
        previous_stage = lead.stage_id
        previous_user = lead.user_id
        previous_team = lead.team_id
        stage_code = lead._stage_code(previous_stage)
        status_code = lead.lead_status_id.code
        is_not_interested = (
            stage_code == "not_interested"
            or status_code == "not_interested"
        )
        is_lost = not lead.active or lead.won_status == "lost"
        is_invalid = (
            (lead.lead_status_id.is_invalid and not is_not_interested)
            or lead.phone_sanitized_blacklisted
            or lead.partner_is_blacklisted
        )

        if is_invalid or lead.won_status == "won":
            action = "manual_review"
        elif is_not_interested or is_lost:
            if lead._brokerage_previous_owner_is_eligible():
                action = lead._brokerage_reopen_for_previous_owner(
                    source,
                    campaign,
                    medium,
                    requested_assignment_type,
                    campaign_policy=campaign_policy,
                )
            elif requested_assignment_type == "round_robin":
                lead._clear_open_brokerage_sla_activities()
                lead.with_context(
                    skip_assignment_history=True,
                    skip_round_robin=True,
                    brokerage_workflow_action=True,
                ).write({
                    "active": True,
                    "lost_reason_id": False,
                    "source_id": source.id,
                    "campaign_id": campaign.id or False,
                    "medium_id": medium.id or False,
                    "not_interested_reassignment_done": False,
                    "campaign_routing_policy_id": campaign_policy.id if campaign_policy else False,
                    "campaign_routing_phase": "primary",
                    "campaign_routing_attempted_user_ids": [(5, 0, 0)],
                    "campaign_routing_exhausted": False,
                })
                reason = _(
                    "Repeat enquiry reassigned because the previous salesperson is unavailable"
                )
                if campaign_policy:
                    campaign_policy.sudo().assign_initial(lead, reason=reason)
                else:
                    self.env[
                        "brokerage.crm.round.robin"
                    ].sudo().assign_lead_by_normal_sequence(lead, reason=reason)
                action = "reopened_round_robin"
            else:
                new_stage = self.env["crm.stage"].sudo().search([
                    ("brokerage_code", "=", "new"),
                ], order="sequence, id", limit=1)
                if not new_stage:
                    raise ValidationError(_(
                        "Configure a New Lead CRM stage before reopening "
                        "manual enquiries."
                    ))
                lead._clear_open_brokerage_sla_activities()
                lead.with_context(
                    skip_assignment_history=True,
                    skip_round_robin=True,
                    brokerage_workflow_action=True,
                ).write({
                    "active": True,
                    "lost_reason_id": False,
                    "source_id": source.id,
                    "campaign_id": campaign.id or False,
                    "medium_id": medium.id or False,
                    "assignment_type": "manual",
                    "stage_id": new_stage.id,
                    "user_id": False,
                    "team_id": False,
                    "assigned_datetime": False,
                    "sla_cycle_active": False,
                    "first_contact_datetime": False,
                    "last_meaningful_update": fields.Datetime.now(),
                    "not_interested_reassignment_done": False,
                })
                action = "reopened_manual"
        else:
            action = "active_duplicate"

        event_number = lead._brokerage_record_repeat_enquiry(
            source,
            campaign,
            medium,
            incoming_name,
            incoming_email,
            incoming_phone,
            requested_assignment_type,
            action,
            previous_stage,
            previous_user,
            previous_team,
        )
        # Reopened assigned leads already receive exactly one assignment alert
        # from their assignment-history event. Other outcomes need a targeted
        # repeat-enquiry alert instead.
        if action in (
            "active_duplicate",
            "manual_review",
            "reopened_manual",
        ):
            recipient = lead._brokerage_repeat_enquiry_recipient()
            if not recipient and previous_team:
                recipient = previous_team.user_id.filtered(
                    lambda user: user.active and not user.share
                )[:1]
            lead._notify_brokerage_repeat_enquiry(
                recipient,
                event_number,
                action,
            )
        return action

    def _apply_round_robin_assignment(self):
        for lead in self:
            source_team = lead.source_id.default_team_id
            # Odoo may inject its normal default team during create even when
            # the API caller did not send team_id. An explicitly configured
            # solo source must win over that implicit default.
            routed_team = (
                source_team
                if (
                    self.env.context.get("force_global_round_robin")
                    and source_team.brokerage_solo_campaign
                )
                else (lead.team_id or source_team)
            )
            if routed_team and routed_team.brokerage_solo_campaign:
                routed_team.sudo().assign_brokerage_solo_lead(
                    lead.sudo(),
                    reason=_("Solo campaign lead assignment"),
                )
                continue
            team = (
                False
                if self.env.context.get("force_global_round_robin")
                else routed_team
            )
            round_robin = self.env["brokerage.crm.round.robin"].sudo()
            if team:
                rule = round_robin.search([
                    ("team_id", "=", team.id), ("active", "=", True)
                ], limit=1)
            else:
                # New external leads rotate through teams by configured
                # sequence. Assignment totals remain reporting values only.
                round_robin.assign_lead_by_normal_sequence(lead.sudo())
                continue
            if not rule:
                scope = team.display_name if team else _("any Sales Team")
                raise ValidationError(_(
                    "No active Round Robin configuration with eligible agents "
                    "exists for %s."
                ) % scope)
            # Configuration and assignment history are intentionally elevated:
            # agents/integration users may create leads but must not receive
            # permission to edit the Round Robin setup itself.
            rule.assign_lead(lead.sudo())

    def _stage_code(self, stage):
        if stage.brokerage_code:
            return stage.brokerage_code
        normalized = (stage.name or "").strip().lower().replace("/", " ")
        normalized = "_".join(normalized.split())
        aliases = {
            "new": "new", "new_lead": "new", "assigned": "assigned",
            "to_be_contacted": "to_be_contacted",
            "contact_attempted": "contact_attempted", "contacted": "contacted",
            "meeting_scheduled": "meeting_scheduled",
            "meeting_completed": "meeting_completed", "forecast": "forecast",
            "hot_booking_expected": "hot",
            "not_interested": "not_interested",
        }
        return aliases.get(normalized)

    @api.depends(
        "active",
        "type",
        "won_status",
        "stage_id",
        "stage_id.brokerage_code",
        "user_id",
    )
    def _compute_brokerage_next_action(self):
        action_by_stage = {
            "assigned": "contact_attempt",
            "to_be_contacted": "contact_attempt",
            "contact_attempted": "contact_attempt",
            "contacted": "schedule_meeting",
            "meeting_scheduled": "complete_meeting",
        }
        for lead in self:
            is_open_opportunity = (
                lead.type == "opportunity"
                and lead.active
                and lead.won_status == "pending"
            )
            lead.brokerage_next_action = (
                action_by_stage.get(lead._stage_code(lead.stage_id))
                if is_open_opportunity
                else False
            )

    @api.depends("brokerage_next_action")
    def _compute_brokerage_next_step_hint(self):
        compatibility_labels = {
            "contact_attempt": _("Next: Record Contact Attempt"),
            "schedule_meeting": _("Next: Schedule Meeting"),
            "complete_meeting": _("Next: Complete Meeting"),
        }
        for lead in self:
            lead.brokerage_next_step_hint = compatibility_labels.get(
                lead.brokerage_next_action,
                False,
            )

    def _find_brokerage_stage(self, code, team=False):
        self.ensure_one()
        target_team = team or self.team_id
        stage = self.env["crm.stage"].search([
            ("brokerage_code", "=", code),
            "|", ("team_ids", "=", False), ("team_ids", "in", target_team.ids),
        ], order="sequence, id", limit=1)
        if stage:
            return stage
        names = {
            "to_be_contacted": "To be Contacted",
            "contact_attempted": "Contact Attempted",
            "contacted": "Contacted",
            "not_interested": "Not Interested",
            "meeting_scheduled": "Meeting Scheduled",
            "meeting_completed": "Meeting Completed",
        }
        return self.env["crm.stage"].search([
            ("name", "=ilike", names.get(code, code)),
            "|", ("team_ids", "=", False), ("team_ids", "in", target_team.ids),
        ], order="sequence, id", limit=1)

    def _prepare_brokerage_assignment_cycle_values(
        self, assignment_type, assigned_datetime=None
    ):
        """Reset transient workflow evidence for a new salesperson cycle."""
        self.ensure_one()
        assigned_datetime = assigned_datetime or fields.Datetime.now()
        assigned_status = self.env[
            "brokerage.crm.lead.status"
        ].sudo().search([("code", "=", "assigned")], limit=1)
        return {
            "assignment_type": assignment_type,
            "assigned_datetime": assigned_datetime,
            "sla_cycle_active": True,
            "first_contact_datetime": False,
            "last_status_update": assigned_datetime,
            "last_meaningful_update": assigned_datetime,
            "lead_status_id": assigned_status.id or False,
            "forecast_remarks": False,
            "final_developer_id": False,
            "final_project_id": False,
            "final_unit_type": False,
            "estimated_property_value": 0,
            "expected_booking_date": False,
        }

    def _brokerage_assignment_snapshot(self):
        """Return a JSON-safe snapshot of fields changed by assignment."""
        self.ensure_one()
        snapshot = {}
        for field_name in self._brokerage_assignment_snapshot_fields:
            field = self._fields[field_name]
            value = self[field_name]
            if field.type == "many2one":
                snapshot[field_name] = value.id or False
            elif field.type == "datetime":
                snapshot[field_name] = (
                    fields.Datetime.to_string(value) if value else False
                )
            elif field.type == "date":
                snapshot[field_name] = (
                    fields.Date.to_string(value) if value else False
                )
            else:
                snapshot[field_name] = value
        return snapshot

    def _brokerage_assignment_snapshot_values(self, snapshot):
        """Convert a stored assignment snapshot back to ORM write values."""
        self.ensure_one()
        values = {}
        snapshot = snapshot or {}
        for field_name in self._brokerage_assignment_snapshot_fields:
            if field_name not in snapshot:
                continue
            field = self._fields[field_name]
            value = snapshot[field_name]
            if field.type == "many2one":
                record = (
                    self.env[field.comodel_name].browse(value).exists()
                    if value
                    else self.env[field.comodel_name]
                )
                values[field_name] = record.id or False
            else:
                values[field_name] = value
        return values

    def _current_assignment_contact_attempts(self):
        self.ensure_one()
        domain = [("lead_id", "=", self.id)]
        if self.assigned_datetime:
            domain.append((
                "attempt_datetime",
                ">=",
                self.assigned_datetime,
            ))
        if self.user_id:
            domain.append(("user_id", "=", self.user_id.id))
        return self.env["brokerage.crm.contact.attempt"].search(domain)

    def _current_assignment_meetings(self):
        self.ensure_one()
        domain = [("lead_id", "=", self.id)]
        if self.assigned_datetime:
            domain.extend([
                "|",
                ("recorded_datetime", ">=", self.assigned_datetime),
                "&",
                ("recorded_datetime", "=", False),
                ("create_date", ">=", self.assigned_datetime),
            ])
        if self.user_id:
            domain.append(("create_uid", "=", self.user_id.id))
        return self.env["brokerage.crm.meeting"].search(domain)

    def _validate_brokerage_stage_move(self, target_stage):
        self.ensure_one()
        code = self._stage_code(target_stage)
        current_code = self._stage_code(self.stage_id)
        # Backward movement is permitted only as far as Contact Attempted.
        # New/Assigned remain protected because moving a progressed lead back
        # into either of those stages would bypass the assignment workflow.
        # Keep this guard limited to pipeline drag/write validation; workflow
        # actions and manager correction tools retain their existing behavior.
        if (
            current_code
            and target_stage.sequence < self.stage_id.sequence
            and code not in ("to_be_contacted", "contact_attempted", "contacted", "not_interested",
                             "meeting_scheduled", "meeting_completed", "forecast",
                             "hot", "won")
        ):
            raise ValidationError(_(
                "Leads cannot be moved backward from %(current)s to "
                "%(target)s by dragging the pipeline card. Backward movement "
                "is allowed only as far as Contact Attempted. Ask a Sales "
                "Manager to use Correct Stage for an earlier correction."
            ) % {
                "current": self.stage_id.display_name,
                "target": target_stage.display_name,
            })

        attempts = self._current_assignment_contact_attempts()
        successful_attempts = attempts.filtered("successful_contact")
        meetings = self._current_assignment_meetings()
        if code == "contact_attempted" and not attempts:
            raise ValidationError(
                _(
                    "The current salesperson must record a Contact Attempt "
                    "after this assignment before moving to Contact Attempted."
                )
            )
        if code == "contacted" and not successful_attempts:
            raise ValidationError(
                _(
                    "The current salesperson must record a successful contact "
                    "after this assignment before moving to Contacted."
                )
            )
        if code in (
            "meeting_scheduled", "meeting_completed", "forecast", "hot",
        ) and not successful_attempts:
            raise ValidationError(_(
                "The current salesperson must record a successful contact "
                "before progressing to meeting and later stages."
            ))
        if code == "meeting_scheduled" and not meetings.filtered(
            lambda meeting: meeting.state in ("scheduled", "rescheduled", "completed")
        ):
            raise ValidationError(
                _(
                    "The current salesperson must schedule and log a meeting "
                    "after this assignment before moving to Meeting Scheduled."
                )
            )
        if code in (
            "meeting_completed", "forecast", "hot"
        ) and not meetings.filtered(
            lambda meeting: meeting.state == "completed"
        ):
            raise ValidationError(
                _(
                    "The current salesperson must complete a meeting created "
                    "after this assignment before moving forward."
                )
            )
        if code == "hot" and not all((
            self.final_developer_id, self.final_project_id,
            self.final_unit_type, self.expected_booking_date,
        )):
            raise ValidationError(
                _(
                    "Final developer, project, unit type, expected booking "
                    "date are required before progressing to Hot / Booking "
                    "Expected."
                )
            )
        if code == "won":
            if current_code != "hot":
                raise ValidationError(_(
                    "The lead must reach Hot / Booking Expected before it "
                    "can be marked Closed Won."
                ))

    @api.constrains(
        "kyc_status",
        "kyc_owner_id",
        "kyc_identity_type",
        "kyc_identity_number",
        "kyc_identity_expiry_date",
        "kyc_nationality_id",
        "kyc_source_of_funds",
        "kyc_document_ids",
    )
    def _check_verified_kyc_details(self):
        required_fields = (
            ("kyc_owner_id", _("KYC Owner")),
            ("kyc_identity_type", _("Identity Document Type")),
            ("kyc_identity_number", _("Identity Document Number")),
            ("kyc_identity_expiry_date", _("Identity Document Expiry")),
            ("kyc_nationality_id", _("Country / Nationality")),
            ("kyc_source_of_funds", _("Source of Funds")),
            ("kyc_document_ids", _("KYC Documents")),
        )
        today = fields.Date.context_today(self)
        for lead in self.filtered(lambda item: item.kyc_status == "verified"):
            missing = [
                label
                for field_name, label in required_fields
                if not lead[field_name]
            ]
            if missing:
                raise ValidationError(_(
                    "Complete these KYC details before marking the KYC as "
                    "Verified: %s"
                ) % ", ".join(missing))
            if lead.kyc_identity_expiry_date < today:
                raise ValidationError(_(
                    "The identity document is expired. Enter a valid document "
                    "before marking the KYC as Verified."
                ))

    @api.constrains(
        "booking_amount",
        "estimated_property_value",
    )
    def _check_booking_amount(self):
        for lead in self:
            if lead.booking_amount < 0:
                raise ValidationError(
                    _("Booking Amount cannot be negative.")
                )
            if (
                lead.booking_amount
                and lead.estimated_property_value
                and lead.booking_amount > lead.estimated_property_value
            ):
                raise ValidationError(_(
                    "Booking Amount cannot exceed the Property Value."
                ))

    @api.constrains(
        "booking_documentation_status_id",
        "booking_document_ids",
    )
    def _check_completed_booking_documentation(self):
        for lead in self.filtered(
            lambda item: item.booking_documentation_status_id.allows_closing
        ):
            if not lead.booking_document_ids:
                raise ValidationError(_(
                    "Attach at least one Booking Document before marking "
                    "the documentation as complete."
                ))

    @api.model
    def _cron_check_brokerage_sla(self):
        now = fields.Datetime.now()
        rules = self.env["brokerage.crm.sla.rule"].search([
            ("active", "=", True),
            ("rule_type", "=", "first_contact"),
        ])
        for rule in rules:
            domain = [
                ("active", "=", True),
                ("user_id", "!=", False),
                ("assigned_datetime", "!=", False),
                ("sla_cycle_active", "=", True),
                (
                    "assignment_type",
                    "in",
                    [
                        "round_robin",
                        "reassignment",
                        "not_interested_reassignment",
                        "solo_campaign",
                    ],
                ),
            ]
            if rule.team_id:
                domain.append(("team_id", "=", rule.team_id.id))
            if rule.source_category:
                domain.append(("source_category", "=", rule.source_category))
            if rule.quality_id:
                domain.append(("lead_quality_id", "=", rule.quality_id.id))
            for lead in self.search(domain):
                if lead.source_id and not lead.source_id.sla_applicable:
                    continue
                if lead._stage_code(lead.stage_id) != "assigned":
                    continue
                lead._process_sla_rule(rule, now)
        return True

    def _process_sla_rule(self, rule, now):
        self.ensure_one()
        assignment_datetime = self.assigned_datetime
        elapsed = self._brokerage_sla_elapsed_minutes(now)
        assigned_to_team_leader = (
            self.team_id
            and self.user_id
            and self.user_id == self.team_id._brokerage_team_leader()
        )
        events = [
            ("reminder_1", rule.reminder_1_minutes),
            ("reminder_2", rule.reminder_2_minutes),
            ("reminder_3", rule.reminder_3_minutes),
        ]
        if assigned_to_team_leader:
            # Escalating a Team-Leader-owned lead back to the same Team
            # Leader is redundant. Replace that hierarchy step with the
            # same-team-first reassignment.
            events.append((
                "reassignment",
                rule.escalation_minutes or rule.reassignment_minutes,
            ))
        else:
            events.extend([
                ("team_leader_escalation", rule.escalation_minutes),
                ("reassignment", rule.reassignment_minutes),
            ])
        for event_type, minutes in events:
            if not minutes or elapsed < minutes:
                continue
            deadline = self._brokerage_sla_deadline(minutes)
            existing = self.env["brokerage.crm.sla.log"].search_count([
                ("lead_id", "=", self.id), ("rule_id", "=", rule.id),
                ("event_type", "=", event_type),
                ("assignment_datetime", "=", assignment_datetime),
            ])
            if existing:
                continue

            if event_type == "reassignment":
                reason = (
                    _(
                        "Automatic reassignment after no contact attempt or qualifying update, "
                    )
                    if assigned_to_team_leader
                    else _(
                        "Automatic reassignment after no contact attempt or qualifying update"
                    )
                )
                if self.campaign_routing_policy_id:
                    reassigned_user = self.campaign_routing_policy_id.sudo().reassign_after_sla(
                        self.sudo(), reason=reason,
                    )
                elif self.team_id.brokerage_solo_campaign:
                    reassigned_user = self.env[
                        "crm.team"
                    ].assign_brokerage_solo_cross_team(
                        self,
                        preferred_team=rule.reassignment_team_id,
                        reason=reason,
                    )
                else:
                    reassigned_user = self.env[
                        "brokerage.crm.round.robin"
                    ].assign_lead_cross_team(
                        self,
                        preferred_team=rule.reassignment_team_id,
                        reason=reason,
                    )
                if not reassigned_user:
                    continue
                self.env["brokerage.crm.sla.log"].create({
                    "lead_id": self.id,
                    "rule_id": rule.id,
                    "assignment_datetime": assignment_datetime,
                    "deadline": deadline,
                    "state": "breached",
                    "completed_at": now,
                    "event_type": event_type,
                })
                self._clear_open_brokerage_sla_activities()
                self.message_post(
                    body=_(
                        "SLA Reassignment triggered after %s minutes."
                    ) % minutes,
                    subtype_xmlid="mail.mt_note",
                )
                continue

            target_user = self.user_id
            if event_type == "team_leader_escalation":
                target_user = self._brokerage_sla_escalation_target(
                    rule,
                )
            sla_log = self.env["brokerage.crm.sla.log"].create({
                "lead_id": self.id, "rule_id": rule.id,
                "assignment_datetime": assignment_datetime,
                "deadline": deadline, "state": "breached",
                "completed_at": now, "event_type": event_type,
                "target_user_id": target_user.id,
            })
            event_label = {
                "reminder_1": _("Reminder 1"),
                "reminder_2": _("Reminder 2"),
                "reminder_3": _("Reminder 3"),
                "team_leader_escalation": _(
                    "Team Leader Escalation"
                ),
            }[event_type]
            self.env["mail.activity"].create({
                "res_model_id": self.env["ir.model"]._get_id("crm.lead"),
                "res_id": self.id,
                "activity_type_id": rule.activity_type_id.id,
                "user_id": target_user.id,
                "date_deadline": fields.Date.context_today(self),
                "summary": _(
                    "SLA %s: update assigned lead"
                ) % event_label,
                "note": _("No contact attempt or qualifying update was recorded within %s minutes.") % minutes,
            })
            self._queue_brokerage_whatsapp_sla(
                target_user,
                event_type,
                minutes,
                rule,
                assignment_datetime,
            )
            self._queue_brokerage_email_sla(
                sla_log,
                target_user,
                minutes,
            )
            self.message_post(
                body=_("SLA %(event)s triggered after %(minutes)s minutes.") % {
                    "event": event_label,
                    "minutes": minutes,
                },
                subtype_xmlid="mail.mt_note",
            )

    def _brokerage_sla_escalation_target(self, rule):
        """Resolve the final escalation recipient: the Team Leader."""
        self.ensure_one()
        team = self.team_id
        team_leader = team._brokerage_team_leader() if team else (
            self.env["res.users"]
        )
        return (
            rule.escalation_user_id
            or team_leader
            or self.user_id
        )

    def _brokerage_sla_elapsed_minutes(self, now):
        """Count elapsed SLA time only inside the team's working calendar."""
        self.ensure_one()
        calendar = (
            self.team_id._brokerage_sla_calendar()
            if self.team_id
            else self.env.company.resource_calendar_id
        )
        if not calendar:
            return (
                (now - self.assigned_datetime).total_seconds() / 60
            )
        duration = calendar.get_work_duration_data(
            self.assigned_datetime,
            now,
            compute_leaves=True,
        )
        return duration["hours"] * 60

    def _brokerage_sla_deadline(self, minutes):
        """Return the wall-clock deadline after N working minutes."""
        self.ensure_one()
        calendar = (
            self.team_id._brokerage_sla_calendar()
            if self.team_id
            else self.env.company.resource_calendar_id
        )
        if not calendar:
            from datetime import timedelta
            return self.assigned_datetime + timedelta(minutes=minutes)
        deadline = calendar.plan_hours(
            minutes / 60,
            self.assigned_datetime,
            compute_leaves=True,
        )
        return (
            fields.Datetime.to_datetime(deadline)
            if deadline
            else self.assigned_datetime
        )

    def _clear_open_brokerage_sla_activities(self):
        activities = self.env["mail.activity"].search([
            ("res_model", "=", "crm.lead"),
            ("res_id", "in", self.ids),
            ("summary", "ilike", "SLA "),
        ])
        activities.unlink()

    def _stop_brokerage_workflows_on_loss(self):
        """Stop automated work when a lead is marked Lost.

        Keep contact-attempt and assignment history records intact. Only
        remove open CRM follow-up activities created by this module and SLA
        activities, so a Lost lead cannot continue generating workflow work.
        """
        activities = self.env["mail.activity"].search([
            ("res_model", "=", "crm.lead"),
            ("res_id", "in", self.ids),
            "|",
            ("brokerage_reminder_datetime", "!=", False),
            ("summary", "ilike", "SLA "),
        ])
        activities.unlink()

    @api.depends(
        "contact_attempt_ids",
        "brokerage_meeting_ids",
        "assignment_history_ids",
    )
    def _compute_brokerage_counts(self):
        for lead in self:
            lead.contact_attempt_count = len(lead.contact_attempt_ids)
            lead.meeting_count = len(lead.brokerage_meeting_ids)
            lead.assignment_history_count = len(
                lead.assignment_history_ids
            )

    @api.depends(
        "user_id",
        "team_id",
        "stage_id",
        "assignment_history_ids.is_recovered",
        "assignment_history_ids.before_snapshot",
    )
    def _compute_can_recover_last_assignment(self):
        recoverable_types = (
            "reassignment",
            "not_interested_reassignment",
        )
        history_model = self.env[
            "brokerage.crm.assignment.history"
        ].sudo()
        for lead in self:
            history = history_model.search(
                [("lead_id", "=", lead.id)],
                order="assigned_datetime desc, id desc",
                limit=1,
            )
            lead.can_recover_last_assignment = bool(
                history
                and history.assignment_type in recoverable_types
                and history.before_snapshot
                and not history.is_recovered
                and lead.user_id == history.new_user_id
                and lead.team_id == history.new_team_id
                and lead._stage_code(lead.stage_id) == "assigned"
            )

    @api.constrains("budget_from", "budget_to")
    def _check_budget_range(self):
        for lead in self:
            if lead.budget_from < 0 or lead.budget_to < 0:
                raise ValidationError(
                    _("Budget values cannot be negative.")
                )

            if (
                lead.budget_from
                and lead.budget_to
                and lead.budget_from > lead.budget_to
            ):
                raise ValidationError(
                    _("Budget From cannot be greater than Budget To.")
                )
            
    @api.constrains("estimated_property_value")
    def _check_estimated_property_value(self):
        for lead in self:
            if lead.estimated_property_value < 0:
                raise ValidationError(
                    _("Estimated Property Value cannot be negative.")
                )
            
    @api.constrains(
        "preferred_developer_id",
        "preferred_project_id",
        "final_developer_id",
        "final_project_id",
    )
    def _check_project_developer_consistency(self):
        for lead in self:
            if (
                lead.preferred_project_id
                and lead.preferred_project_id.developer_id
                != lead.preferred_developer_id
            ):
                raise ValidationError(
                    _(
                        "The preferred project does not belong to "
                        "the selected preferred developer."
                    )
                )

            if (
                lead.final_project_id
                and lead.final_project_id.developer_id
                != lead.final_developer_id
            ):
                raise ValidationError(
                    _(
                        "The final project does not belong to "
                        "the selected final developer."
                    )
                )
            
    @api.onchange("preferred_developer_id")
    def _onchange_preferred_developer_id(self):
        if (
            self.preferred_project_id
            and self.preferred_project_id.developer_id
            != self.preferred_developer_id
        ):
            self.preferred_project_id = False


    @api.onchange("final_developer_id")
    def _onchange_final_developer_id(self):
        if (
            self.final_project_id
            and self.final_project_id.developer_id
            != self.final_developer_id
        ):
            self.final_project_id = False

    def action_view_contact_attempts(self):
        self.ensure_one()

        return {
            "type": "ir.actions.act_window",
            "name": _("Contact Attempts"),
            "res_model": "brokerage.crm.contact.attempt",
            "view_mode": "list,form",
            "domain": [("lead_id", "=", self.id)],
            "context": {
                "default_lead_id": self.id,
            },
        }

    def action_view_brokerage_meetings(self):
        self.ensure_one()

        return {
            "type": "ir.actions.act_window",
            "name": _("Meetings"),
            "res_model": "brokerage.crm.meeting",
            "view_mode": "list,form",
            "domain": [("lead_id", "=", self.id)],
            "context": {
                "default_lead_id": self.id,
            },
        }


    def action_view_assignment_history(self):
        self.ensure_one()

        return {
            "type": "ir.actions.act_window",
            "name": _("Assignment History"),
            "res_model": "brokerage.crm.assignment.history",
            "view_mode": "list,form",
            "domain": [("lead_id", "=", self.id)],
            "context": {
                "default_lead_id": self.id,
                "create": False,
                "edit": False,
                "delete": False,
            },
        }

    def action_recover_last_assignment(self):
        self.ensure_one()
        history = self.env[
            "brokerage.crm.assignment.history"
        ].sudo().search(
            [("lead_id", "=", self.id)],
            order="assigned_datetime desc, id desc",
            limit=1,
        )
        if not history:
            raise ValidationError(_("No assignment is available to recover."))
        return {
            "type": "ir.actions.act_window",
            "name": _("Recover Previous Assignment"),
            "res_model": "brokerage.crm.assignment.recovery.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_lead_id": self.id,
                "default_assignment_history_id": history.id,
            },
        }
