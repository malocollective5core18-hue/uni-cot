from django.db import models
from django.contrib.postgres.indexes import GinIndex
from core.storage import PrivateWorkbookCloudinaryStorage
import uuid
import json

# Helper function for generating UUIDs (avoid lambda in model defaults)
def generate_uuid():
    return str(uuid.uuid4())

# Create your models here.

class CountdownCard(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('cancelled', 'Cancelled'),
        ('completed', 'Completed'),
    ]
    
    id = models.CharField(max_length=36, primary_key=True, default=generate_uuid)
    title = models.TextField()
    description = models.TextField()
    file_url = models.TextField()
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    created_by = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    version = models.IntegerField(default=1)
    is_published = models.BooleanField(default=True)

    class Meta:
        db_table = 'countdown_cards'
        ordering = ['-created_at']
        verbose_name_plural = 'Countdown Cards'
        indexes = [
            models.Index(fields=['status', 'is_published', 'created_by', '-created_at'], name='core_cc_status_idx'),
            models.Index(fields=['created_by', '-created_at'], name='core_cc_owner_idx'),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.id:
            self.id = str(uuid.uuid4())
        super().save(*args, **kwargs)


class ImagePost(models.Model):
    CATEGORY_CHOICES = [
        ('critical', 'Critical'),
        ('important', 'Important'),
        ('entertainment', 'Entertainment'),
        ('additional', 'Additional'),
    ]
    
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('expired', 'Expired'),
        ('cancelled', 'Cancelled'),
    ]
    
    id = models.CharField(max_length=36, primary_key=True, default=generate_uuid)
    title = models.TextField()
    description = models.TextField(blank=True, null=True)
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, default='important')
    cloudinary_public_id = models.TextField(blank=True, null=True)
    cloudinary_url = models.TextField()
    cloudinary_format = models.CharField(max_length=50, blank=True, null=True)
    target_url = models.TextField(blank=True, null=True)
    display_order = models.IntegerField(default=0)
    expires_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    created_by = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    version = models.IntegerField(default=1)

    class Meta:
        db_table = 'image_posts'
        ordering = ['display_order', '-created_at']
        verbose_name = 'Image Post'
        verbose_name_plural = 'Image Posts'
        indexes = [
            models.Index(fields=['status', 'created_by', 'display_order', '-created_at'], name='core_img_status_idx'),
            models.Index(fields=['created_by', 'category'], name='core_img_owner_cat_idx'),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.id:
            self.id = str(uuid.uuid4())
        super().save(*args, **kwargs)


# ============================================
# USER MANAGEMENT MODELS
# ============================================

class User(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('flagged', 'Flagged'),
        ('inactive', 'Inactive'),
        ('banned', 'Banned'),
    ]
    
    ROLE_CHOICES = [
        ('member', 'Member'),
        ('admin', 'Admin'),
        ('moderator', 'Moderator'),
    ]
    
    id = models.AutoField(primary_key=True)
    uuid = models.CharField(max_length=36, default=generate_uuid, unique=True)
    full_name = models.CharField(max_length=255)
    registration_number = models.CharField(max_length=100, unique=True)
    email = models.CharField(max_length=255, unique=True, blank=True, null=True)
    phone = models.CharField(max_length=50, blank=True, null=True)
    password_hash = models.CharField(max_length=255, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    is_verified = models.BooleanField(default=False)
    is_admin = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    group_name = models.CharField(max_length=100, blank=True, null=True)
    role = models.CharField(max_length=50, choices=ROLE_CHOICES, default='member')
    case_info = models.TextField(blank=True, null=True)
    custom_fields = models.JSONField(default=dict, blank=True)
    flagged_reason = models.TextField(blank=True, null=True)
    flagged_by = models.IntegerField(blank=True, null=True)
    flagged_at = models.DateTimeField(blank=True, null=True)
    last_login = models.DateTimeField(blank=True, null=True)
    login_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.IntegerField(blank=True, null=True)

    class Meta:
        db_table = 'users'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', 'is_active', '-created_at'], name='core_user_owner_active_idx'),
            models.Index(fields=['created_by', 'status'], name='core_user_owner_status_idx'),
            models.Index(fields=['created_by', 'group_name'], name='core_user_owner_group_idx'),
            models.Index(fields=['group_name', 'is_active'], name='core_user_group_active_idx'),
        ]

    def __str__(self):
        return self.full_name


class UserGroup(models.Model):
    ASSIGNMENT_MODE_CHOICES = [('normal', 'Normal'), ('restrict', 'Restricted')]
    id = models.AutoField(primary_key=True)
    group_name = models.CharField(max_length=100, unique=True)
    group_code = models.CharField(max_length=20, unique=True, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    max_members = models.IntegerField(default=50)
    assignment_mode = models.CharField(max_length=10, choices=ASSIGNMENT_MODE_CHOICES, default='normal')
    current_members = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    is_flagged = models.BooleanField(default=False)
    flagged_reason = models.TextField(blank=True, null=True)
    leader_id = models.IntegerField(blank=True, null=True)
    created_by = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'user_groups'
        ordering = ['group_name']
        indexes = [
            models.Index(fields=['created_by', 'is_active', 'group_name'], name='core_grp_owner_active_idx'),
            models.Index(fields=['created_by', 'is_flagged'], name='core_grp_owner_flag_idx'),
            models.Index(fields=['leader_id'], name='core_grp_leader_idx'),
        ]

    def __str__(self):
        return self.group_name


class UserGroupMember(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('pending', 'Pending'),
        ('removed', 'Removed'),
    ]
    
    id = models.AutoField(primary_key=True)
    user_id = models.IntegerField()
    group_id = models.IntegerField()
    joined_at = models.DateTimeField(auto_now_add=True)
    is_leader = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')

    class Meta:
        db_table = 'user_group_members'
        unique_together = ('user_id', 'group_id')
        indexes = [
            models.Index(fields=['group_id', 'status', 'joined_at'], name='core_gm_group_status_idx'),
            models.Index(fields=['user_id', 'status'], name='core_gm_user_status_idx'),
            models.Index(fields=['user_id', 'group_id', 'status'], name='core_gm_user_group_status_idx'),
        ]

    def __str__(self):
        return f"User {self.user_id} in Group {self.group_id}"


class Property(models.Model):
    CATEGORY_CHOICES = [
        ('lost', 'Lost'),
        ('found', 'Found'),
        ('claimed', 'Claimed'),
        ('unclaimed', 'Unclaimed'),
    ]
    
    id = models.AutoField(primary_key=True)
    item_name = models.CharField(max_length=255)
    description = models.TextField()
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, default='lost')
    location = models.CharField(max_length=255, blank=True, null=True)
    date_found = models.DateTimeField(blank=True, null=True)
    image_url = models.TextField(blank=True, null=True)
    property_type = models.CharField(max_length=100, blank=True, null=True)
    registration_number = models.CharField(max_length=100, blank=True, null=True)
    contact_info = models.CharField(max_length=255, blank=True, null=True)
    reported_by = models.IntegerField(blank=True, null=True)
    claimed_by = models.IntegerField(blank=True, null=True)
    claimant_name = models.CharField(max_length=255, blank=True, null=True)
    claimant_contact = models.CharField(max_length=255, blank=True, null=True)
    claim_proof = models.TextField(blank=True, null=True)
    claimed_at = models.DateTimeField(blank=True, null=True)
    status = models.CharField(max_length=20, default='open')
    created_by = models.IntegerField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'properties'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['created_by', 'category', 'status', '-created_at'], name='core_prop_owner_cat_stat_idx'),
            models.Index(fields=['created_by', 'status', '-created_at'], name='core_prop_owner_status_idx'),
            models.Index(fields=['registration_number'], name='core_prop_reg_idx'),
        ]

    def __str__(self):
        return self.item_name


class SystemSetting(models.Model):
    SETTING_TYPE_CHOICES = [
        ('string', 'String'),
        ('integer', 'Integer'),
        ('boolean', 'Boolean'),
        ('json', 'JSON'),
    ]
    
    id = models.AutoField(primary_key=True)
    setting_key = models.CharField(max_length=100)
    setting_value = models.TextField(blank=True, null=True)
    setting_type = models.CharField(max_length=20, choices=SETTING_TYPE_CHOICES, default='string')
    description = models.TextField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.IntegerField(blank=True, null=True)
    created_by = models.IntegerField(blank=True, null=True)

    class Meta:
        db_table = 'system_settings'
        constraints = [
            models.UniqueConstraint(fields=['setting_key', 'created_by'], name='uniq_setting_per_owner'),
        ]
        indexes = [
            models.Index(fields=['created_by', 'setting_key'], name='core_set_owner_key_idx'),
        ]

    def __str__(self):
        return self.setting_key


class FounderTimetableSource(models.Model):
    """The current founder-published workbook shared with every tenant."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    file = models.FileField(upload_to='system/timetables/', storage=PrivateWorkbookCloudinaryStorage())
    original_filename = models.CharField(max_length=255)
    student_sheet_name = models.CharField(max_length=100, blank=True, default='')
    version = models.PositiveIntegerField(default=1)
    uploaded_by_id = models.BigIntegerField(blank=True, null=True)
    uploaded_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'core_foundertimetablesource'


class TenantTimetableState(models.Model):
    """Owner-managed timetable state isolated by the tenant schema."""
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    state = models.JSONField(default=dict, blank=True)
    source_version = models.PositiveIntegerField(default=0)
    revision = models.PositiveIntegerField(default=1)
    updated_by_owner_id = models.BigIntegerField(blank=True, null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'core_tenanttimetablestate'


class RegistrationFormField(models.Model):
    """Model to store registration form field definitions"""
    FIELD_TYPE_CHOICES = [
        ('text', 'Text'),
        ('email', 'Email'),
        ('number', 'Number'),
        ('date', 'Date'),
        ('select', 'Select/Dropdown'),
        ('textarea', 'Text Area'),
        ('tel', 'Phone Number'),
    ]
    
    id = models.AutoField(primary_key=True)
    field_name = models.CharField(max_length=100)
    field_key = models.CharField(max_length=100, help_text="Unique identifier for the field (e.g., full_name, email)")
    field_type = models.CharField(max_length=20, choices=FIELD_TYPE_CHOICES, default='text')
    field_label = models.CharField(max_length=255)
    placeholder = models.CharField(max_length=255, blank=True, null=True)
    options = models.TextField(blank=True, null=True, help_text="JSON array for select options")
    is_required = models.BooleanField(default=False)
    display_order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_by = models.IntegerField(blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'registration_form_fields'
        ordering = ['display_order', 'id']
        indexes = [
            models.Index(fields=['created_by', 'is_active', 'display_order', 'id'], name='core_reg_owner_active_idx'),
        ]

    def __str__(self):
        return self.field_label


# ============================================
# EXTERNAL TABLES MODELS
# ============================================

class ExternalTable(models.Model):
    id = models.AutoField(primary_key=True)
    table_name = models.CharField(max_length=100, unique=True, db_index=True)
    fields_schema = models.JSONField(default=list, blank=True)
    hidden_columns = models.JSONField(default=list, blank=True)
    record_count = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True, db_index=True)
    is_visible = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.IntegerField(blank=True, null=True, db_index=True)
    
    class Meta:
        db_table = 'external_tables'
        indexes = [
            models.Index(fields=['created_by', 'is_active', 'is_visible'], name='core_ext_owner_visible_idx'),
            models.Index(fields=['created_by', 'table_name'], name='core_ext_owner_name_idx'),
        ]
    
    def __str__(self):
        return self.table_name
    
    def clean(self):
        if isinstance(self.fields_schema, str):
            try:
                self.fields_schema = json.loads(self.fields_schema)
            except json.JSONDecodeError:
                self.fields_schema = []
        if not isinstance(self.fields_schema, list):
            self.fields_schema = []
        if not isinstance(self.hidden_columns, list):
            self.hidden_columns = []
    
    def get_fields_list(self):
        if isinstance(self.fields_schema, list):
            return self.fields_schema
        if isinstance(self.fields_schema, str):
            try:
                return json.loads(self.fields_schema)
            except:
                return []
        return []
    
    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class ExternalTableRecord(models.Model):
    id = models.AutoField(primary_key=True)
    table = models.ForeignKey(ExternalTable, on_delete=models.CASCADE, related_name='records', db_index=True)
    data = models.JSONField(default=dict, blank=True)
    # Signup identity must be a real column so PostgreSQL can enforce it when
    # requests arrive concurrently. Other kinds of external-table records use
    # the empty value and are intentionally outside this constraint.
    registration_number = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    
    class Meta:
        db_table = 'external_table_records'
        indexes = [
            models.Index(fields=['table', '-created_at']),
            GinIndex(fields=['data']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['table', 'registration_number'],
                condition=models.Q(registration_number__gt=''),
                name='core_ext_table_reg_uniq',
            ),
        ]
    
    def __str__(self):
        return f"Record {self.id} in {self.table.table_name}"
    
    def clean(self):
        if isinstance(self.data, str):
            try:
                self.data = json.loads(self.data)
            except json.JSONDecodeError:
                self.data = {}
        if not isinstance(self.data, dict):
            self.data = {}
        registration_number = self.data.get('registration_number', '')
        self.registration_number = (
            registration_number.strip() if isinstance(registration_number, str) else ''
        )
    
    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)
