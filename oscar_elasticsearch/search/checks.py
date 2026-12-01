from pathlib import Path

from django.core import checks
from django.template import TemplateDoesNotExist, TemplateSyntaxError, Variable
from django.template.base import VariableNode
from django.template.loader import get_template
from django.template.loader_tags import ExtendsNode, IncludeNode

PACKAGE_DIR = Path(__file__).resolve().parent

# Templates that render facets, and that a project may have overridden.
FACET_TEMPLATES = (
    "oscar/search/partials/facet.html",
    "oscar/search/results.html",
    "oscar/catalogue/browse.html",
)

# The deprecated FacetBucketItem methods that facet links were built with.
DEPRECATED_LOOKUPS = {"select_url", "deselect_url"}


@checks.register(checks.Tags.templates)
def check_link_based_facet_templates(
    app_configs=None, **kwargs
):  # pylint: disable=W0613
    """
    Warns about project templates that still render facets as links.

    Facets are rendered as a form with checkboxes, so crawlers have no links to
    follow. Templates overriding the default ones that still use the links
    (``item.select_url``, ``item.deselect_url``) don't match that. The templates
    those overrides include or extend are checked as well, as long as their name
    is a literal, any other name is only known when rendering.
    """
    warnings = []
    seen = set()
    todo = list(FACET_TEMPLATES)

    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)

        try:
            template = get_template(name).template
        except (TemplateDoesNotExist, TemplateSyntaxError):
            # a template that is missing or broken is not what this check is about
            continue

        # the templates of this package are fine, so are the ones they include
        if PACKAGE_DIR in Path(template.origin.name).resolve().parents:
            continue

        lookups = {
            lookup
            for node in template.nodelist.get_nodes_by_type(VariableNode)
            if isinstance(node.filter_expression.var, Variable)
            for lookup in node.filter_expression.var.lookups or ()
            if lookup in DEPRECATED_LOOKUPS
        }
        if lookups:
            warnings.append(
                checks.Warning(
                    "The template %s (%s) still renders facets as links: it uses %s."
                    % (name, template.origin.name, ", ".join(sorted(lookups))),
                    hint=(
                        "Facets are now a form with checkboxes named "
                        "'selected_facets' with the value item.facet_value, see "
                        "oscar_elasticsearch/search/templates/oscar/search/partials/facet.html. "
                        "item.select_url and item.deselect_url are deprecated and "
                        "will be removed. Copy the new markup into your template, "
                        "and update css and javascript that targets the old links "
                        "or the .facet_checkbox / .facet_url classes."
                    ),
                    id="oscar_elasticsearch.W001",
                )
            )

        for node in template.nodelist.get_nodes_by_type((IncludeNode, ExtendsNode)):
            expression = (
                node.template if isinstance(node, IncludeNode) else node.parent_name
            )
            if isinstance(expression.var, str):
                todo.append(expression.var)

    return warnings
