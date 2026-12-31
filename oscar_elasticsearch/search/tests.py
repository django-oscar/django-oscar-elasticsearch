import doctest
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from time import sleep
from django.conf import settings as django_settings
from django.core.management import call_command
from django.db import connection
from django.template import engines
from django.test import override_settings
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from oscar.core.loading import get_class, get_model
from oscar.test.factories import (
    ProductFactory,
    OrderFactory,
    OrderLineFactory,
)

import oscar_elasticsearch.search.format
import oscar_elasticsearch.search.utils
from oscar_elasticsearch.search.checks import check_link_based_facet_templates
from oscar_elasticsearch.search.facets import Facet
from oscar_elasticsearch.search.views.base import BaseSearchView, log_ignored_facets

Product = get_model("catalogue", "Product")
Category = get_model("catalogue", "Category")

update_index_products = get_class("search.helpers", "update_index_products")
update_index_categories = get_class("search.helpers", "update_index_categories")

ProductElasticsearchIndex = get_class("search.api.product", "ProductElasticsearchIndex")
CategoryElasticsearchIndex = get_class(
    "search.api.category", "CategoryElasticsearchIndex"
)


def load_tests(loader, tests, ignore):  # pylint: disable=W0613
    tests.addTests(doctest.DocTestSuite(oscar_elasticsearch.search.format))
    tests.addTests(doctest.DocTestSuite(oscar_elasticsearch.search.utils))
    return tests


class ElasticSearchViewTest(TestCase):
    fixtures = [
        "search/auth",
        "catalogue/catalogue",
    ]

    @classmethod
    def setUpClass(cls):
        # clear search index
        call_command("update_oscar_index")
        super().setUpClass()

    def setUp(self):
        super().setUp()
        update_index_products(Product.objects.values_list("id", flat=True))
        sleep(3)

    def test_search_bikini(self):
        url = reverse("search:search")
        response = self.client.get("%s?q=bikini" % url)
        self.assertContains(response, "Hermes Bikini")

    def test_search_suggestion(self):
        url = reverse("search:search")
        response = self.client.get("%s?q=prods" % url)
        self.assertEqual(response.context["suggestion"], "produ")

    def test_child_upc_search_suggests_parent(self):
        url = reverse("search:search")
        # searching for child upc
        response = self.client.get("%s?q=kq8000" % url)
        self.assertEqual(response.context["paginator"].count, 1)
        self.assertEqual(response.context["paginator"].instances[0].upc, "jk4000")
        # searching for child title
        response = self.client.get("%s?q=forty" % url)
        self.assertEqual(response.context["paginator"].count, 1)
        self.assertEqual(response.context["paginator"].instances[0].upc, "jk4000")

    def test_browse(self):
        url = reverse("catalogue:index")
        response = self.client.get(url)
        self.assertContains(response, "second")
        self.assertContains(response, "serious product")
        self.assertContains(response, "Hubble Photo")
        self.assertContains(response, "Hermes Bikini")

    def test_catagory(self):
        url = reverse("catalogue:category", args=("root", 1))
        response = self.client.get(url)
        self.assertContains(response, "Hubble Photo")
        self.assertContains(response, "Hermes Bikini")

    def test_no_stockrecord_and_not_public(self):
        self.test_catagory()

        hubble = Product.objects.get(pk=3)
        hubble.is_public = False
        hubble.save()

        update_index_products([hubble.pk])
        sleep(2)

        url = reverse("catalogue:category", args=("root", 1))
        response = self.client.get(url)
        self.assertNotContains(response, "Hubble Photo")


class TestSearchApi(TestCase):
    fixtures = [
        "search/auth",
        "catalogue/catalogue",
    ]

    @classmethod
    def setUpClass(cls):
        # clear search index
        call_command("update_oscar_index")
        super().setUpClass()

    def setUp(self):
        super().setUp()
        update_index_products(Product.objects.values_list("id", flat=True))
        update_index_categories(Category.objects.values_list("id", flat=True))
        sleep(3)

    product_search_api = ProductElasticsearchIndex()
    category_search_api = CategoryElasticsearchIndex()

    def test_product_search(self):
        results, total_hits = self.product_search_api.search()

        self.assertEqual(results.count(), 6)
        self.assertEqual(total_hits, 6)

        results, total_hits = self.product_search_api.search(query_string="bikini")

        self.assertEqual(results.count(), 1)
        self.assertEqual(total_hits, 1)

    def test_category_search(self):
        results, total_hits = self.category_search_api.search()

        self.assertEqual(results.count(), 2)
        self.assertEqual(total_hits, 2)

        results, total_hits = self.category_search_api.search(query_string="bridge")

        self.assertEqual(results.count(), 1)
        self.assertEqual(total_hits, 1)

    def test_product_search_with_category_name(self):
        results, total_hits = self.product_search_api.search(query_string="Bridge")

        self.assertEqual(results.count(), 4)
        self.assertEqual(total_hits, 4)

        results, total_hits = self.product_search_api.search(query_string="Ambulant")

        self.assertEqual(results.count(), 6)
        self.assertEqual(total_hits, 6)


class ManagementCommandsTestCase(TestCase):
    fixtures = [
        "search/auth",
        "catalogue/catalogue",
    ]

    def setUp(self):
        # Clear index before each test
        with ProductElasticsearchIndex().reindex() as index:
            self.product_index = index
            index.reindex_objects(Product.objects.none())

        with CategoryElasticsearchIndex().reindex() as index:
            self.category_index = index
            index.reindex_objects([])

        super().setUp()

    def test_update_index_products(self):
        results, total_hits = self.product_index.search()
        self.assertEqual(results.count(), 0)
        self.assertEqual(total_hits, 0)

        call_command("update_index_products")
        sleep(3)

        results, total_hits = self.product_index.search()
        self.assertEqual(results.count(), 6)
        self.assertEqual(total_hits, 6)

    @patch("oscar_elasticsearch.search.settings.INDEXING_CHUNK_SIZE", 2)
    def test_update_index_products_multiple_chunks(self):
        results, total_hits = self.product_index.search()
        self.assertEqual(results.count(), 0)
        self.assertEqual(total_hits, 0)

        with CaptureQueriesContext(connection) as queries:
            call_command("update_index_products")
        sleep(3)

        # Nothing should be missed across chunk boundaries...
        results, total_hits = self.product_index.search()
        self.assertEqual(results.count(), 6)
        self.assertEqual(total_hits, 6)

        # ...and pagination between chunks should not rely on OFFSET, which
        # forces the database to scan and discard every preceding row and
        # gets slower with every chunk on large tables.
        for query in queries.captured_queries:
            self.assertNotIn("OFFSET", query["sql"].upper())

    def test_update_index_categories(self):
        results, total_hits = self.category_index.search()
        self.assertEqual(results.count(), 0)
        self.assertEqual(total_hits, 0)

        call_command("update_index_categories")
        sleep(3)

        results, total_hits = self.category_index.search()
        self.assertEqual(results.count(), 2)
        self.assertEqual(total_hits, 2)

    @patch("oscar_elasticsearch.search.settings.INDEXING_CHUNK_SIZE", 1)
    def test_update_index_categories_multiple_chunks(self):
        results, total_hits = self.category_index.search()
        self.assertEqual(results.count(), 0)
        self.assertEqual(total_hits, 0)

        with CaptureQueriesContext(connection) as queries:
            call_command("update_index_categories")
        sleep(3)

        # Nothing should be missed across chunk boundaries...
        results, total_hits = self.category_index.search()
        self.assertEqual(results.count(), 2)
        self.assertEqual(total_hits, 2)

        # ...and pagination between chunks should not rely on OFFSET, which
        # forces the database to scan and discard every preceding row and
        # gets slower with every chunk on large tables.
        for query in queries.captured_queries:
            self.assertNotIn("OFFSET", query["sql"].upper())

    @patch("oscar_elasticsearch.search.settings.INDEXING_CHUNK_SIZE", 1000)
    def test_update_index_products_num_queries(self):
        def create_parent_child_products():
            for _ in range(10):
                parent = ProductFactory(
                    structure="parent",
                    stockrecords=[],
                    categories=Category.objects.all(),
                )
                for _ in range(5):
                    ProductFactory(structure="child", parent=parent, categories=[])

        create_parent_child_products()
        self.assertEqual(Product.objects.count(), 66)  # 6 inside the fixtures

        with self.assertNumQueries(24):
            call_command("update_index_products")

        # create 10 extra product with each 5 childs
        create_parent_child_products()

        # The amount of queries should not change.
        with self.assertNumQueries(24):
            call_command("update_index_products")

    def test_popularity_based_on_order_lines(self):
        products = []
        for i in range(5):
            product = ProductFactory(
                title=f"VERY UNIQUE TITLE - {i + 1}", categories=[]
            )
            products.append(product)

        call_command("update_index_products")

        results, total_hits = ProductElasticsearchIndex().search(
            query_string="VERY UNIQUE TITLE", raw_results=True
        )
        self.assertEqual(total_hits, 5)
        for hit in results["hits"]["hits"]:
            self.assertEqual(
                hit["_source"]["popularity"],
                None,
                "no orders place yet, so popularity should be None",
            )

        order = OrderFactory()
        for i, product in enumerate(products):
            quantity = int(product.title.split("-")[-1].strip())
            for _ in range(quantity):
                OrderLineFactory(order=order, product=product)

        call_command("update_index_products")

        results, total_hits = ProductElasticsearchIndex().search(
            query_string="VERY UNIQUE TITLE", raw_results=True
        )
        self.assertEqual(total_hits, 5)
        for hit in results["hits"]["hits"]:
            title = hit["_source"]["title"]
            quantity = int(title.split("-")[-1].strip())
            self.assertEqual(
                hit["_source"]["popularity"],
                quantity,
            )

    def test_exception_does_not_delete_index(self):
        call_command("update_index_products")
        sleep(3)

        results, total_hits = self.product_index.search()
        self.assertEqual(results.count(), 6)
        self.assertEqual(total_hits, 6)

        with self.assertRaises(Exception):
            with ProductElasticsearchIndex().reindex() as index:
                # Trigger an error by not passing products
                index.reindex_objects(Category.objects.all())
                sleep(3)

        # It should still have the same amount of products.
        results, total_hits = self.product_index.search()
        self.assertEqual(results.count(), 6)
        self.assertEqual(total_hits, 6)

    def test_parent_child_attributes_merging(self):
        parent = Product.objects.get(pk=6)
        child = Product.objects.get(pk=7)

        child_henkie = child.attribute_values.filter(attribute__code="henkie").first()
        child_subtitle = child.attribute_values.filter(
            attribute__code="subtitle"
        ).first()
        parent_henkie = parent.attribute_values.filter(attribute__code="henkie").first()

        self.assertEqual(child_henkie.value, "child henkie value")
        self.assertEqual(child_subtitle.value, "child subtitle value")
        self.assertEqual(parent_henkie.value, "parent henkie value")

        call_command("update_index_products")
        sleep(3)

        results, total_hits = ProductElasticsearchIndex().search(
            query_string=parent.upc, raw_results=True
        )
        self.assertEqual(total_hits, 1)

        hit = results["hits"]["hits"][0]
        attrs = hit["_source"]["attrs"]
        string_attrs = hit["_source"]["string_attrs"]

        self.assertEqual(
            attrs["henkie"],
            ["parent henkie value", "child henkie value"],
            "Parent and child henkie values should be merged into list",
        )
        self.assertEqual(
            attrs["subtitle"],
            "child subtitle value",
            "Child subtitle should be included even when parent has no subtitle",
        )

        self.assertIn(
            "forty five", string_attrs, "Child title should be in string_attrs"
        )
        self.assertIn("kq8000", string_attrs, "Child UPC should be in string_attrs")
        self.assertIn(
            "child henkie value", string_attrs, "Child henkie should be in string_attrs"
        )
        self.assertIn(
            "child subtitle value",
            string_attrs,
            "Child subtitle should be in string_attrs",
        )


class TestBrowsableItems(TestCase):

    def test_child_products_hidden_in_category_view(self):
        for _ in range(2):
            parent = ProductFactory(structure="parent", stockrecords=[])
            for _ in range(5):
                ProductFactory(structure="child", parent=parent, categories=[])

        call_command("update_index_products")
        sleep(3)

        url = reverse("catalogue:index")
        response = self.client.get(url)
        products = response.context_data["page_obj"].object_list

        self.assertEqual(len(products), 2)
        self.assertFalse(any([product.structure == "child" for product in products]))


class TestRangeFacetFilters(SimpleTestCase):
    def test_range_filters_match_aggregation_boundaries(self):
        view = BaseSearchView()
        view.aggs_definitions = [{"name": "price", "type": "range"}]
        view.form = SimpleNamespace(
            selected_multi_facets={"price": ["*-10.25", "10.25-20", "20-*"]}
        )

        ranges = [
            {"range": {"price": {"lt": Decimal("10.25")}}},
            {"range": {"price": {"gte": Decimal("10.25"), "lt": Decimal("20")}}},
            {"range": {"price": {"gte": Decimal("20")}}},
        ]
        self.assertEqual(view.get_facet_filters(), [{"bool": {"should": ranges}}])


class TestUnknownFacets(TestCase):
    fixtures = [
        "search/auth",
        "catalogue/catalogue",
    ]

    @classmethod
    def setUpClass(cls):
        call_command("update_oscar_index")
        super().setUpClass()

    def setUp(self):
        super().setUp()
        update_index_products(Product.objects.values_list("id", flat=True))
        sleep(3)

    def test_unknown_selected_facet_is_ignored(self):
        # selected_facets comes straight from the url, so it can name a facet
        # that is not configured at all.
        url = reverse("search:search")
        response = self.client.get(
            "%s?q=bikini&selected_facets=attrs.nonexisting:henk" % url
        )
        self.assertContains(response, "Hermes Bikini")

    def test_unknown_selected_facet_does_not_affect_results(self):
        url = reverse("catalogue:index")
        response = self.client.get(url)
        expected = response.context_data["paginator"].count

        response = self.client.get("%s?selected_facets=bogus:1" % url)
        self.assertEqual(response.context_data["paginator"].count, expected)


class TestFacetMissingFromIndex(TestCase):
    """
    A facet that was added to the settings after products with that attribute
    were indexed must not break the page.
    """

    fixtures = [
        "search/auth",
        "catalogue/catalogue",
    ]

    @classmethod
    def setUpClass(cls):
        call_command("update_oscar_index")
        super().setUpClass()

    def test_facet_on_dynamically_mapped_attribute_does_not_break_page(self):
        # The field was indexed before it was a facet, so elasticsearch mapped
        # it dynamically as text, which cannot be aggregated on.
        es = get_class("search.backend", "es")
        index = ProductElasticsearchIndex().get_index_name()
        es.index(
            index=index,
            id="dynamic-brand",
            body={"title": "dynamic", "attrs": {"brand": "acme"}},
            refresh=True,
        )
        mapping = es.indices.get_mapping(index=index)
        properties = list(mapping.values())[0]["mappings"]["properties"]
        self.assertEqual(properties["attrs"]["properties"]["brand"]["type"], "text")

        facets = [{"name": "attrs.brand", "label": "Brand", "type": "term"}]
        url = reverse("catalogue:index")
        log_ignored_facets.cache_clear()
        with patch(
            "oscar_elasticsearch.search.views.base.BaseSearchView.aggs_definitions",
            facets,
        ):
            with self.assertLogs("oscar_elasticsearch.search.views.base") as logs:
                response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertIn("update_oscar_index", logs.output[0])
            self.assertIn("attrs.brand", logs.output[0])

            # logged only once, but selecting the facet must keep working
            with self.assertNoLogs("oscar_elasticsearch.search.views.base"):
                response = self.client.get(url + "?selected_facets=attrs.brand:acme")
            self.assertEqual(response.status_code, 200)


class TestFacetRendering(SimpleTestCase):
    """
    Facets render as a GET form with checkboxes. The select/deselect urls on
    the items are deprecated, but stay for templates that still render links.
    """

    path = "/search/?q=bikini&sort_by=title-asc&page=3&selected_facets=color:red&selected_facets=size:L"

    def make_facet(self, path=None):
        definition = {"name": "color", "label": "Color", "type": "term"}
        buckets = [
            {"key": "red", "doc_count": 2},
            {"key": "blue", "doc_count": 1},
        ]
        return Facet(definition, buckets, buckets, path or self.path, ["red"])

    def render(self, template, facet):
        return (
            engines["django"]
            .from_string(template)
            .render({"name": facet.name(), "items": facet.results()})
        )

    def test_form_params_keep_other_params_but_not_own_selection_or_page(self):
        params = next(iter(self.make_facet().results())).form_params()
        self.assertEqual(
            sorted(params),
            [
                ("q", "bikini"),
                ("selected_facets", "size:L"),
                ("sort_by", "title-asc"),
            ],
        )

    def test_facet_value(self):
        items = {item.key: item for item in self.make_facet().results()}
        self.assertEqual(items["red"].facet_value(), "color:red")

    def test_facet_template_renders_form_without_links(self):
        html = (
            engines["django"]
            .get_template("oscar/search/partials/facet.html")
            .render(
                {
                    "name": "Color",
                    "items": self.make_facet().results(),
                }
            )
        )
        self.assertIn('<form method="get"', html)
        self.assertNotIn("<a ", html)
        # oscar's ui.js navigates away on change for this class
        self.assertNotIn("facet_checkbox", html)
        self.assertIn('<input type="hidden" name="q" value="bikini"', html)
        self.assertIn('name="selected_facets" value="size:L"', html)
        # own selection is expressed by the checkboxes, not by hidden inputs
        self.assertEqual(html.count('value="color:red"'), 1)
        self.assertRegex(html, r'value="color:red"\s+checked')
        self.assertNotRegex(html, r'value="color:blue"\s+checked')
        self.assertNotIn("page", html)

    def test_urls_still_work_for_link_based_templates(self):
        # deprecated: a project overriding facet.html with links keeps working
        with self.assertWarns(DeprecationWarning):
            html = self.render(
                "{% for item in items %}"
                '<a href="{% if item.selected %}{{ item.deselect_url }}'
                '{% else %}{{ item.select_url }}{% endif %}">{{ item }}</a>'
                "{% endfor %}",
                self.make_facet(),
            )
        # selected facet links to its removal, the other adds itself; paging resets
        red, blue = html.split("</a>")[:2]
        self.assertNotIn("color%3Ared", red)
        self.assertIn("selected_facets=size%3AL", red)
        self.assertIn("selected_facets=color%3Ablue", blue)
        self.assertNotIn("page=", html)


class TestFacetFormInViews(TestCase):
    fixtures = [
        "search/auth",
        "catalogue/catalogue",
    ]

    @classmethod
    def setUpClass(cls):
        call_command("update_oscar_index")
        super().setUpClass()

    def setUp(self):
        super().setUp()
        update_index_products(Product.objects.values_list("id", flat=True))
        sleep(3)

    def test_search_page_facets_are_forms(self):
        response = self.client.get(reverse("search:search") + "?q=bikini")
        self.assertEqual(response.status_code, 200)
        if response.context["has_facets"]:
            self.assertContains(response, 'name="selected_facets"')
            self.assertNotContains(response, 'rel="nofollow"')

    def test_submitted_facet_form_filters_like_the_url(self):
        url = reverse("catalogue:index")
        response = self.client.get(url)
        for facet in response.context_data["facet_data"].values():
            item = next(iter(facet.results()))
            via_form = self.client.get(url, {"selected_facets": item.facet_value()})
            via_url = self.client.get(item.select_url())
            self.assertEqual(
                via_form.context_data["paginator"].count,
                via_url.context_data["paginator"].count,
            )

    def test_selection_survives_selecting_in_another_facet(self):
        # oscar's own catalogue/browse.html includes facet.html as well, with
        # only name and items, every facet form has to keep the other selections.
        url = reverse("catalogue:index")
        response = self.client.get(url)
        facets = list(response.context_data["facet_data"].values())
        first, second = facets[0], facets[1]
        selected = next(iter(first.results())).facet_value()
        response = self.client.get(url, {"selected_facets": selected})
        html = response.content.decode()
        # second facet's form
        form = html.split('onchange="this.submit()"')[2].split("</form>")[0]
        self.assertIn(
            '<input type="hidden" name="selected_facets" value="%s"' % selected, form
        )
        self.assertNotIn(next(iter(second.results())).facet_value() + '" checked', form)


class TestLinkBasedFacetTemplatesCheck(SimpleTestCase):
    def check_with_override(self, filename, content=None, **more_files):
        with tempfile.TemporaryDirectory() as directory:
            files = {filename: content, **more_files}
            for name, text in files.items():
                if text is None:
                    continue
                path = Path(directory, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            templates = [dict(t) for t in django_settings.TEMPLATES]
            templates[0]["DIRS"] = [directory, *templates[0].get("DIRS", [])]
            with override_settings(TEMPLATES=templates):
                return check_link_based_facet_templates()

    def test_default_templates_are_fine(self):
        self.assertEqual(self.check_with_override("unused.html"), [])

    def test_override_with_links_is_reported(self):
        found = self.check_with_override(
            "oscar/search/partials/facet.html",
            '{% for item in items %}<a href="{{ item.select_url }}">{{ item }}</a>{% endfor %}',
        )
        self.assertEqual([w.id for w in found], ["oscar_elasticsearch.W001"])
        self.assertIn("oscar/search/partials/facet.html", found[0].msg)
        self.assertIn("select_url", found[0].msg)
        self.assertIn("selected_facets", found[0].hint)

    def test_included_and_extended_templates_are_followed(self):
        found = self.check_with_override(
            "oscar/search/results.html",
            '{% extends "oscar/search/results.html" %}'
            '{% block column_left %}{% include "shop/facets.html" %}{% endblock %}',
            **{
                "shop/facets.html": '{% include "shop/facet.html" %}',
                "shop/facet.html": '{% if x %}<a href="{{ item.select_url }}">x</a>{% endif %}',
            },
        )
        self.assertEqual(len(found), 1)
        self.assertIn("shop/facet.html", found[0].msg)

    def test_include_loops_do_not_hang(self):
        found = self.check_with_override(
            "oscar/search/results.html",
            '{% include "shop/a.html" %}',
            **{
                "shop/a.html": '{% include "shop/b.html" %}',
                "shop/b.html": '{% include "shop/a.html" %}{{ item.deselect_url }}',
            },
        )
        self.assertEqual(len(found), 1)

    def test_broken_template_does_not_break_the_check(self):
        found = self.check_with_override(
            "oscar/search/results.html", "{% load nonexistent_library %}"
        )
        self.assertEqual(found, [])

    def test_override_without_links_is_fine(self):
        found = self.check_with_override(
            "oscar/search/results.html",
            '{% extends "oscar/search/results.html" %}{% block title %}x{% endblock %}',
        )
        self.assertEqual(found, [])
