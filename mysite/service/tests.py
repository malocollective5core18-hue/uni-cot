from unittest.mock import patch
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.contrib.auth.hashers import check_password, make_password

from customers.models import CRTenant, TenantProvisioningJob, get_public_tenant_domain
from core.models import TenantTimetableState, User as CoreUser, UserGroup, UserGroupMember
from service.models import OwnerUser, Member, Comment
from service.views import _find_member_login_record
from service import views as service_views
from mysite.tests.helpers import CacheIsolationMixin


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class OwnerSignupTests(CacheIsolationMixin, TestCase):
    @patch("service.views.create_owner_tenant", side_effect=RuntimeError("boom"))
    def test_register_view_rolls_back_owner_when_tenant_creation_fails(self, mocked_create_owner_tenant):
        response = self.client.post(
            reverse("service:register"),
            {
                "program_name": "Computer Science",
                "email": "owner@example.com",
                "password": "secret123",
                "confirm_password": "secret123",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(OwnerUser.objects.count(), 0)
        self.assertContains(
            response,
            "Registration could not be completed right now. Please try again in a moment.",
        )
        mocked_create_owner_tenant.assert_called_once()

    @patch("service.views.create_owner_tenant", side_effect=RuntimeError("boom"))
    def test_api_create_tenant_rolls_back_owner_when_tenant_creation_fails(self, mocked_create_owner_tenant):
        response = self.client.post(
            reverse("service:api_create_tenant"),
            data='{"program_name":"Computer Science","email":"owner@example.com","password":"secret123"}',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 500)
        self.assertJSONEqual(
            response.content,
            {"error": "Tenant registration failed. Please try again later."},
        )
        self.assertEqual(OwnerUser.objects.count(), 0)
        mocked_create_owner_tenant.assert_called_once()

    @patch("customers.provisioning.schedule_tenant_provisioning", side_effect=RuntimeError("thread unavailable"))
    def test_signup_succeeds_when_on_commit_provisioning_launch_fails(self, mocked_schedule):
        with self.assertLogs("customers.models", level="ERROR"), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("service:register"),
                {
                    "program_name": "Signup Kick Failure",
                    "email": "signup-kick-failure@example.com",
                    "password": "secret123",
                    "confirm_password": "secret123",
                },
                follow=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(OwnerUser.objects.filter(email="signup-kick-failure@example.com").count(), 1)
        mocked_schedule.assert_called_once()


class TenantDomainConfigTests(TestCase):
    @patch.dict(
        "os.environ",
        {"PUBLIC_TENANT_DOMAIN": "https://uni-cot-1-0ujy.onrender.com"},
        clear=False,
    )
    def test_public_tenant_domain_strips_protocol(self):
        self.assertEqual(get_public_tenant_domain(), "uni-cot-1-0ujy.onrender.com")


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class CrossDeviceLoginTests(CacheIsolationMixin, TestCase):
    def test_owner_dashboard_timetable_status_stays_query_bounded(self):
        tenant = SimpleNamespace(
            id=501,
            schema_name="timetable_status_tenant",
            subdomain="timetable-status",
            tenant_key="T" * 20,
            owner_id=9501,
            provisioning_state=CRTenant.PROVISIONING_READY,
            is_active=True,
            is_subscription_active=True,
            days_remaining=30,
            primary_domain_url=None,
        )
        owner = SimpleNamespace(
            id=tenant.owner_id,
            tenant=tenant,
            is_active=True,
            phone_number="",
            email="timetable-owner@example.com",
            program_name="Timetable Owner",
        )
        request = RequestFactory().get("/owner-dashboard/")
        request.session = {"service_user": {"user_type": "owner", "owner_id": owner.id}}
        empty_members = Member.objects.none()
        empty_comments = Comment.objects.none()
        empty_timetable_state = TenantTimetableState.objects.none()
        with (
            patch("service.views._get_owner_by_id", return_value=owner),
            patch("service.views.cache.get", return_value={
                "member_count": 0, "comment_count": 0, "pending_count": 0,
                "approved_count": 0, "rejected_count": 0,
            }),
            patch("service.views.Member.objects.filter", return_value=empty_members),
            patch("service.views.Comment.objects.filter", return_value=empty_comments),
            patch("service.views.TenantTimetableState.objects.filter", return_value=empty_timetable_state),
        ):
            with CaptureQueriesContext(connection) as queries:
                response = service_views.owner_dashboard(request)

        self.assertLessEqual(len(queries), 5, queries.captured_queries)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Timetable Source Not Uploaded")
        self.assertContains(response, "/t/timetable-status/501/")
        self.assertContains(response, 'id="ownerCourseSearch"')
        self.assertContains(response, 'id="openOwnerTimetableOverview"')
        self.assertContains(response, 'id="ownerTimetableOverviewDialog"')
        self.assertContains(response, '/api/timetable/catalogue/')
        self.assertContains(
            response,
            f"/t/timetable-status/501/{tenant.tenant_key}/timetable/",
        )
        self.assertNotContains(response, 'href="/t/timetable-status/501/' + tenant.tenant_key + '/system/#timetable"')
        self.assertNotContains(response, "setup=1")

    def test_public_member_login_lookup_does_not_query_tenants(self):
        with self.assertNumQueries(0):
            record = _find_member_login_record("BCIT-001", "member123")

        self.assertIsNone(record)

    def test_owner_can_log_in_from_public_service_page(self):
        owner = OwnerUser.objects.create(
            email="owner@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )

        response = self.client.post(
            reverse("service:login"),
            {
                "login_identifier": "owner@example.com",
                "password": "secret123",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.url.endswith(reverse("service:owner_dashboard")),
            response.url,
        )
        session = self.client.session
        self.assertEqual(session["service_user"]["owner_id"], owner.id)
        self.assertEqual(session["service_user"]["user_type"], "owner")

    def test_owner_dashboard_handles_missing_phone_number_during_login(self):
        owner = OwnerUser.objects.create(
            email="owner-null-phone@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
            phone_number="",
        )

        response = self.client.post(
            reverse("service:login"),
            {
                "login_identifier": "owner-null-phone@example.com",
                "password": "secret123",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Owner Dashboard")
        self.assertTrue(response.wsgi_request.session["service_user"]["owner_id"], owner.id)

    def test_owner_login_rejects_pending_tenant_until_it_is_ready(self):
        owner = OwnerUser.objects.create(
            email="owner-pending@example.com",
            program_name="Pending Tenant",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        CRTenant.objects.create(
            name="Pending Tenant",
            schema_name="pending_tenant",
            subdomain="pending-tenant",
            tenant_key="A" * 20,
            owner=owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_PENDING,
        )

        with patch("customers.provisioning.schedule_tenant_provisioning") as mocked_schedule:
            response = self.client.post(
                reverse("service:login"),
                {
                    "login_identifier": "owner-pending@example.com",
                    "password": "secret123",
                },
                follow=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith(reverse("service:welcome")), response.url)
        self.assertEqual(self.client.session.get("service_user"), None)
        mocked_schedule.assert_called_once_with(owner.tenant.id)
        self.assertEqual(owner.tenant.provisioning_job.status, "queued")

    @patch("customers.provisioning.threading.Thread")
    def test_pending_owner_login_is_throttled_to_one_provisioning_launch(self, mocked_thread):
        from customers import provisioning

        provisioning._REQUEST_KICKS.clear()
        owner = OwnerUser.objects.create(
            email="owner-new-pending@example.com",
            program_name="New Pending Tenant",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        CRTenant.objects.create(
            name="New Pending Tenant",
            schema_name="new_pending_tenant",
            subdomain="new-pending-tenant",
            tenant_key="B" * 20,
            owner=owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_PENDING,
        )

        for _ in range(2):
            response = self.client.post(
                reverse("service:login"),
                {"login_identifier": owner.email, "password": "secret123"},
                follow=False,
            )
            self.assertEqual(response.status_code, 302)

        self.assertEqual(mocked_thread.call_count, 1)
        self.assertTrue(TenantProvisioningJob.objects.filter(tenant=owner.tenant).exists())
        provisioning._REQUEST_KICKS.clear()

    @patch("customers.provisioning.schedule_tenant_provisioning", side_effect=RuntimeError("thread unavailable"))
    def test_pending_owner_login_survives_provisioning_launch_failure(self, mocked_schedule):
        owner = OwnerUser.objects.create(
            email="owner-kick-failure@example.com",
            program_name="Kick Failure Tenant",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        CRTenant.objects.create(
            name="Kick Failure Tenant",
            schema_name="kick_failure_tenant",
            subdomain="kick-failure-tenant",
            tenant_key="C" * 20,
            owner=owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_PENDING,
        )

        with self.assertLogs("service.views", level="ERROR"):
            response = self.client.post(
                reverse("service:login"),
                {"login_identifier": owner.email, "password": "secret123"},
                follow=False,
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session.get("service_user"), None)
        mocked_schedule.assert_called_once_with(owner.tenant.id)

    @patch("customers.provisioning.schedule_tenant_provisioning")
    def test_pending_owner_dashboard_creates_missing_job_and_schedules(self, mocked_schedule):
        owner = OwnerUser.objects.create(
            email="owner-dashboard-pending@example.com",
            program_name="Dashboard Pending Tenant",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        tenant = CRTenant.objects.create(
            name="Dashboard Pending Tenant",
            schema_name="dashboard_pending_tenant",
            subdomain="dashboard-pending-tenant",
            tenant_key="D" * 20,
            owner=owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_PENDING,
        )
        session = self.client.session
        session["service_user"] = {"user_type": "owner", "owner_id": owner.id}
        session.save()

        response = self.client.get(reverse("service:owner_dashboard"), follow=False)

        self.assertEqual(response.status_code, 302)
        job = TenantProvisioningJob.objects.get(tenant=tenant)
        self.assertEqual(job.status, TenantProvisioningJob.STATUS_QUEUED)
        mocked_schedule.assert_called_once_with(tenant.id)


    def test_django_admin_can_log_in_from_welcome_page_to_founder_dashboard(self):
        founder = get_user_model().objects.create_user(
            username="founder",
            email="founder@example.com",
            password="secret123",
            is_staff=True,
        )

        response = self.client.post(
            reverse("service:login"),
            {
                "login_identifier": founder.email,
                "password": "secret123",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith("/founder/saas-control/"), response.url)

    def test_member_login_still_requires_owner_domain(self):
        owner = OwnerUser.objects.create(
            email="owner@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        Member.objects.create(
            owner=owner,
            reg_number="BCIT-001",
            program_name="BCIT",
            password=make_password("member123"),
            is_active=True,
        )

        response = self.client.post(
            reverse("service:login"),
            {
                "login_identifier": "BCIT-001",
                "password": "member123",
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please log in from your owner domain.")


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class CsrfApiFlowTests(CacheIsolationMixin, TestCase):
    def test_welcome_sets_csrf_cookie_and_owner_api_post_accepts_it(self):
        client = Client(enforce_csrf_checks=True)

        welcome_response = client.get("/service/welcome/", secure=True)
        self.assertEqual(welcome_response.status_code, 200)
        self.assertIn("csrftoken", client.cookies)

        csrf_token = client.cookies["csrftoken"].value

        register_response = client.post(
            reverse("service:register"),
            {
                "program_name": "BCIT",
                "email": "csrf-owner@example.com",
                "password": "secret123",
                "confirm_password": "secret123",
            },
            HTTP_X_CSRFTOKEN=csrf_token,
            HTTP_REFERER="https://testserver/service/welcome/",
            follow=False,
            secure=True,
        )

        self.assertEqual(register_response.status_code, 302)

        csrf_token = client.cookies["csrftoken"].value
        api_response = client.post(
            "/api/users/",
            data='{"full_name":"Test Member","registration_number":"BCIT-001"}',
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            HTTP_REFERER="https://testserver/service/welcome/",
            secure=True,
        )

        self.assertEqual(api_response.status_code, 201)

    def test_api_post_without_csrf_returns_json_403(self):
        client = Client(enforce_csrf_checks=True)

        response = client.post(
            "/api/users/",
            data='{"full_name":"No Token","registration_number":"BCIT-999"}',
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            secure=True,
        )

        self.assertEqual(response.status_code, 403)
        self.assertJSONEqual(
            response.content,
            {
                "success": False,
                "error": "CSRF verification failed.",
                "reason": response.json()["reason"],
            },
        )


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class MemberRegistrationPersistenceTests(CacheIsolationMixin, TestCase):
    def test_api_create_member_creates_missing_main_registry_record(self):
        owner = OwnerUser.objects.create(
            email="owner@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        session = self.client.session
        session["service_user"] = {
            "user_type": "owner",
            "owner_id": owner.id,
            "email": owner.email,
            "program_name": owner.program_name,
        }
        session.save()

        response = self.client.post(
            reverse("service:api_create_member"),
            data='{"reg_number":"BCIT-001","program_name":"BCIT","password":"member123"}',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Member.objects.filter(owner=owner, reg_number="BCIT-001").exists())
        self.assertTrue(
            CoreUser.objects.filter(
                created_by=owner.id,
                registration_number="BCIT-001",
                is_active=True,
                is_verified=True,
                role="member",
            ).exists()
        )


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class OwnerMemberManagementTests(CacheIsolationMixin, TestCase):
    def setUp(self):
        self.owner = OwnerUser.objects.create(
            email="owner@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        session = self.client.session
        session["service_user"] = {
            "user_type": "owner",
            "owner_id": self.owner.id,
            "email": self.owner.email,
            "program_name": self.owner.program_name,
        }
        session.save()

    def test_owner_can_update_member_and_reset_password(self):
        member = Member.objects.create(
            owner=self.owner,
            reg_number="BCIT-001",
            program_name="BCIT",
            password=make_password("oldpass"),
            is_active=True,
        )
        CoreUser.objects.create(
            full_name="BCIT-001",
            registration_number="BCIT-001",
            created_by=self.owner.id,
            is_active=True,
            is_verified=True,
            role="member",
        )

        response = self.client.post(
            reverse("service:update_member", args=[member.id]),
            {
                "reg_number": "BCIT-002",
                "program_name": "BCIT Updated",
                "status": "inactive",
                "password": "newpass",
                "confirm_password": "newpass",
            },
            follow=False,
        )

        self.assertEqual(response.status_code, 302)
        member.refresh_from_db()
        self.assertEqual(member.reg_number, "BCIT-002")
        self.assertEqual(member.program_name, "BCIT Updated")
        self.assertFalse(member.is_active)
        self.assertTrue(check_password("newpass", member.password))
        self.assertTrue(
            CoreUser.objects.filter(
                created_by=self.owner.id,
                registration_number="BCIT-002",
                is_active=False,
                is_verified=True,
            ).exists()
        )

    def test_owner_can_delete_member_and_related_registry_records(self):
        member = Member.objects.create(
            owner=self.owner,
            reg_number="BCIT-001",
            program_name="BCIT",
            password=make_password("member123"),
            is_active=True,
        )
        core_user = CoreUser.objects.create(
            full_name="BCIT-001",
            registration_number="BCIT-001",
            created_by=self.owner.id,
            is_active=True,
            is_verified=True,
            role="member",
        )
        group = UserGroup.objects.create(
            group_name="Group 1",
            max_members=10,
            current_members=1,
            created_by=self.owner.id,
        )
        UserGroupMember.objects.create(user_id=core_user.id, group_id=group.id, status="active")

        response = self.client.post(reverse("service:delete_member", args=[member.id]), follow=False)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Member.objects.filter(id=member.id).exists())
        self.assertFalse(CoreUser.objects.filter(id=core_user.id).exists())
        self.assertFalse(UserGroupMember.objects.filter(user_id=core_user.id).exists())
        group.refresh_from_db()
        self.assertEqual(group.current_members, 0)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class ReplyCommentTests(CacheIsolationMixin, TestCase):
    def test_member_can_reply_to_approved_comment(self):
        owner = OwnerUser.objects.create(
            email="owner@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        member = Member.objects.create(
            owner=owner,
            reg_number="BCIT-001",
            program_name="BCIT",
            password=make_password("member123"),
            is_active=True,
        )
        comment = Comment.objects.create(
            member=member,
            owner=owner,
            content="Great service",
            rating=5,
            status="approved",
        )

        session = self.client.session
        session["service_user"] = {
            "user_type": "member",
            "member_id": member.id,
            "owner_id": owner.id,
        }
        session.save()

        response = self.client.post(
            reverse("service:reply_comment", args=[comment.id]),
            {"content": "Thank you"},
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(comment.replies.filter(content="Thank you", member=member).exists())

    def test_member_can_like_approved_comment(self):
        owner = OwnerUser.objects.create(
            email="owner2@example.com",
            program_name="BCIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        member = Member.objects.create(
            owner=owner,
            reg_number="BCIT-002",
            program_name="BCIT",
            password=make_password("member123"),
            is_active=True,
        )
        comment = Comment.objects.create(
            member=member,
            owner=owner,
            content="Great service",
            rating=5,
            status="approved",
        )

        session = self.client.session
        session["service_user"] = {
            "user_type": "member",
            "member_id": member.id,
            "owner_id": owner.id,
        }
        session.save()

        response = self.client.post(
            reverse("service:react_comment", args=[comment.id, "like"]),
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        comment.refresh_from_db()
        self.assertEqual(comment.likes, 1)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SESSION_ENGINE="django.contrib.sessions.backends.db",
)
class OwnerAdminLoginTests(CacheIsolationMixin, TestCase):
    class SessionStub(dict):
        def cycle_key(self):
            return None

        def set_expiry(self, seconds):
            self.expiry = seconds

    @patch("service.views._rate_limit", return_value=True)
    def test_owner_admin_rate_limit_returns_retry_after(self, rate_limit):
        response = self.client.post(
            reverse("service:api_owner_admin_login"),
            data='{}',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "60")

    @patch("service.views._get_tenant_from_request")
    def test_owner_admin_login_uses_current_tenant_context(self, mocked_get_tenant):
        owner = OwnerUser.objects.create(
            email="tenant-owner@example.com",
            program_name="NIT",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        mocked_get_tenant.return_value = SimpleNamespace(
            id=3,
            subdomain="nit",
            tenant_key="K" * 20,
            name="NIT",
            owner_id=owner.id,
            owner=owner,
            is_active=True,
        )

        response = self.client.post(
            reverse("service:api_owner_admin_login"),
            data='{"email":"tenant-owner@example.com","password":"secret123","tenant_slug":"nit","tenant_id":"3"}',
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(
            response.content,
            {
                "success": True,
                "owner": {
                    "id": owner.id,
                    "email": owner.email,
                    "program_name": owner.program_name,
                },
                "session": {
                    "authenticated": True,
                    "owner": {
                        "id": owner.id,
                        "email": owner.email,
                        "program_name": owner.program_name,
                    },
                    "tenant": {
                        "id": 3,
                        "name": "NIT",
                        "subdomain": "nit",
                        "tenant_key": "K" * 20,
                        "path_base": f"/t/nit/3/{'K' * 20}",
                    },
                },
            },
        )

    @patch("service.views._rate_limit", return_value=False)
    @patch("service.views._get_tenant_from_request", return_value=None)
    @patch("service.views._get_owner_by_email")
    def test_owner_login_resolves_own_tenant_without_submitted_slug_and_uses_one_query(
        self, mocked_owner, mocked_request_tenant, mocked_rate_limit,
    ):
        owner = OwnerUser.objects.create(
            email="automatic-tenant@example.com",
            program_name="Computer Information Technology",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        tenant = CRTenant.objects.create(
            name=owner.program_name,
            schema_name="automatic_tenant_owner",
            subdomain="automatic-tenant-owner",
            tenant_key="A" * 20,
            owner=owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_READY,
        )
        mocked_owner.return_value = owner
        request = RequestFactory().post(
            "/service/api/owner-admin-login/",
            data='{"email":"automatic-tenant@example.com","password":"secret123"}',
            content_type="application/json",
        )
        request.session = self.SessionStub()
        with self.assertNumQueries(1):
            response = service_views.api_owner_admin_login(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["session"]["tenant"]["id"], tenant.id)
        self.assertEqual(response.json()["session"]["tenant"]["path_base"], tenant.path_base)
        self.assertEqual(request.session["tenant_id"], tenant.id)

    @patch("service.views._rate_limit", return_value=False)
    @patch("service.views._get_tenant_from_request", return_value=None)
    @patch("service.views._get_owner_by_email")
    def test_owner_login_rejects_submitted_slug_that_does_not_match_owner_tenant(
        self, mocked_owner, mocked_request_tenant, mocked_rate_limit,
    ):
        owner = OwnerUser.objects.create(
            email="slug-check@example.com", program_name="Slug Check",
            password=make_password("secret123"), is_owner=True, is_active=True,
        )
        CRTenant.objects.create(
            name=owner.program_name, schema_name="slug_check_owner",
            subdomain="slug-check-owner", tenant_key="S" * 20, owner=owner,
            is_active=True, provisioning_state=CRTenant.PROVISIONING_READY,
        )
        mocked_owner.return_value = owner
        request = RequestFactory().post(
            "/service/api/owner-admin-login/",
            data='{"email":"slug-check@example.com","password":"secret123","tenant_slug":"someone-elses-tenant"}',
            content_type="application/json",
        )
        request.session = self.SessionStub()
        response = service_views.api_owner_admin_login(request)

        self.assertEqual(response.status_code, 403)
        self.assertIn("not your tenant", response.json()["error"].lower())

    @patch("service.views._rate_limit", return_value=False)
    @patch("service.views._get_tenant_from_request")
    @patch("service.views._get_owner_by_email")
    def test_owner_login_rejects_another_owners_tenant_path(
        self, mocked_owner, mocked_request_tenant, mocked_rate_limit,
    ):
        owner = OwnerUser.objects.create(
            email="path-owner@example.com", program_name="Path Owner",
            password=make_password("secret123"), is_owner=True, is_active=True,
        )
        mocked_owner.return_value = owner
        mocked_request_tenant.return_value = SimpleNamespace(owner_id=owner.id + 100)
        request = RequestFactory().post(
            "/t/another-owner/3/" + "T" * 20 + "/service/api/owner-admin-login/",
            data='{"email":"path-owner@example.com","password":"secret123"}',
            content_type="application/json",
        )
        request.session = self.SessionStub()

        response = service_views.api_owner_admin_login(request)

        self.assertEqual(response.status_code, 403)
        self.assertNotIn("tenant_id", request.session)

    def test_owner_session_resolves_active_tenant_from_public_system_path(self):
        owner = OwnerUser.objects.create(
            email="public-system-owner@example.com",
            program_name="NIT Public System",
            password=make_password("secret123"),
            is_owner=True,
            is_active=True,
        )
        tenant = CRTenant.objects.create(
            name="NIT Public System",
            schema_name="nit_public_system_owner",
            subdomain="nit-public-system-owner",
            tenant_key="Q" * 20,
            owner=owner,
            is_active=True,
            provisioning_state=CRTenant.PROVISIONING_READY,
        )
        session = self.client.session
        session["service_user"] = {"user_type": "owner", "owner_id": owner.id}
        session["tenant_id"] = tenant.id
        session.save()

        response = self.client.get(reverse("service:api_owner_admin_session"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["authenticated"], True)
        self.assertEqual(response.json()["session"]["tenant"]["id"], tenant.id)
        self.assertEqual(response["Cache-Control"], "private, no-store")
