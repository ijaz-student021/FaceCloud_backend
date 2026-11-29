"""GET /api/images/my/?organization=<id>|personal: a member's photos filed under one organization, or under their personal workspace."""
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework.test import APITestCase

from organizations.models import OrganizationMembership
from organizations.services import create_organization, create_personal_organization

from .models import ImageUpload, UploadBatch

User = get_user_model()


class OrganizationFilterTests(APITestCase):
    def setUp(self):
        make = lambda name: User.objects.create_user(username=name, email=f"{name}@example.com", password="OrchidRiver!4729", is_email_verified=True)
        self.user, self.owner, self.other = make("of-user"), make("of-owner"), make("of-other")
        self.team = create_organization(name="Team", owner=self.owner)
        OrganizationMembership.objects.create(organization=self.team, user=self.user, role=OrganizationMembership.Role.MEMBER)
        OrganizationMembership.objects.create(organization=self.team, user=self.other, role=OrganizationMembership.Role.MEMBER)
        self.personal = create_personal_organization(self.user)
        for owner, organization, name in (
            (self.user, self.team, "team.jpg"), (self.user, self.personal, "mine.jpg"), (self.user, None, "old.jpg"), (self.other, self.team, "theirs.jpg"),
        ):
            batch = UploadBatch.objects.create(owner=owner, upload_type="single", organization=organization)
            ImageUpload.objects.create(owner=owner, batch=batch, original_name=name, status="uploaded")
        self.client.force_authenticate(self.user)

    def names(self, **params):
        response = self.client.get(reverse("my-image-list"), params)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        return sorted(row["original_name"] for row in (body["results"] if isinstance(body, dict) else body))

    def test_one_organization_lists_only_my_photos_filed_there(self):
        self.assertEqual(self.names(organization=self.team.pk), ["team.jpg"])              # never another member's photo

    def test_personal_lists_my_workspace_and_older_unfiled_uploads(self):
        self.assertEqual(self.names(organization="personal"), ["mine.jpg", "old.jpg"])

    def test_without_the_filter_everything_of_mine_is_listed(self):
        self.assertEqual(self.names(), ["mine.jpg", "old.jpg", "team.jpg"])

    def test_another_organizations_id_is_empty_and_nonsense_is_refused(self):
        self.assertEqual(self.names(organization=999999), [])
        self.assertEqual(self.client.get(reverse("my-image-list"), {"organization": "abc"}).status_code, 400)
