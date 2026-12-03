"""Who sees the whole order on a production job.

The Rover page and outsource Molyar jobs show a reduced order: no client phone, address,
map, dates or the link to the order. Only the production head, assembly managers and
superusers see it in full. Enforced in the API serializers (`api/serializers/orders.py`)."""

from __future__ import annotations

from oauth.constants import PAINTER_PERMISSION, ROVER_PERMISSION
from order.assembly.constants import ASSEMBLY_MANAGER_PERMISSION

# keys of the nested `order` block that a restricted viewer must not get
RESTRICTED_ORDER_FIELDS = (
    "address",
    "address_link",
    "lat",
    "lon",
    "map_url",
    "end_date",
    "deadline",
)


def sees_full_order(user) -> bool:
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    return bool(
        user.is_superuser
        or user.has_perm("oauth.user_production_head")
        or user.has_perm(f"assembly.{ASSEMBLY_MANAGER_PERMISSION}")
    )


def folder_scoped(user) -> bool:
    """Rover/Molyar workers (role flag `user_rover` / `user_painter`) who are not full
    viewers: they read only the «Дизайн» folder, whatever filer.* permissions they hold
    through other groups or personal grants, and never write."""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if user.is_superuser or sees_full_order(user):
        return False
    return bool(
        user.has_perm(f"oauth.{ROVER_PERMISSION}") or user.has_perm(f"oauth.{PAINTER_PERMISSION}")
    )


def strip_order(order_data: dict | None) -> dict | None:
    """Blank the private fields of a serialized order block (in place)."""
    if not order_data:
        return order_data
    for key in RESTRICTED_ORDER_FIELDS:
        if key in order_data:
            order_data[key] = None
    client = order_data.get("client")
    if isinstance(client, dict):
        client["phone"] = None
    return order_data


DESIGN_FOLDER_NAME = "Дизайн"


def design_folder_access(user, folder):
    """The «Дизайн» folder that gives `user` read access to `folder` (the folder itself or
    an ancestor of it), or None.

    Rover and Molyar workers have no filer permissions: they see only the design folder
    (the «Дизайн» folder under the metering folder, see `order.rover.dto.design_folder_id`)
    of an order they work on, and everything below it:
    - rover: `rover.view_rover` and the order has a Rover row (rovers are not split per worker);
    - molyar: any part (open or done) of the order's Painter job belongs to the user's team.
    Both also read the order's «Деталировка» folder (`Detailing.folder`) on the same terms."""
    from django.db.models import Q
    from filer.models import Folder

    from order.constants import not_cancelled
    from order.detailing.models import Detailing
    from order.models import Order
    from order.painter.models import Painter
    from order.painter.services import ready_for_painter
    from order.rover.models import Rover

    if user is None or not getattr(user, "is_authenticated", False) or folder is None:
        return None
    is_rover = user.has_perm("rover.view_rover")
    is_painter = user.has_perm("painter.view_painter")
    if not (is_rover or is_painter):
        return None
    node, depth, owner, chain = folder, 0, None, []
    while node is not None and depth < 20:
        chain.append(node)
        if node.name == DESIGN_FOLDER_NAME and node.parent_id:
            # after the order is made «Дизайн» sits under the order folder; before, under
            # the metering folder
            orders = Order.objects.filter(folder_id=node.parent_id)
            if not orders.exists():
                orders = Order.objects.filter(metering__folder_id=node.parent_id)
            if orders.exists():
                owner = orders
                break
        node = Folder.objects.filter(pk=node.parent_id).first() if node.parent_id else None
        depth += 1
    if owner is None:
        # the order's «Деталировка» folder (or a folder inside it): a rover job, or a
        # Molyar job one of the user's team parts is in (same rule as «Дизайн»)
        allowed = Q(pk__in=[])
        if is_rover:
            allowed |= Q(order__rover__isnull=False)
        if is_painter:
            allowed |= Q(
                order__in=ready_for_painter(Painter.objects.filter(parts__type__user=user))
                .filter(not_cancelled())  # a cancelled order's files are closed to molyars
                .values("order_id")
            )
        hits = set(
            Detailing.objects.filter(folder_id__in=[n.pk for n in chain])
            .filter(allowed)
            .values_list("folder_id", flat=True)
        )
        return next((n for n in chain if n.pk in hits), None)
    if is_rover and Rover.objects.filter(order__in=owner).exists():
        return node
    jobs = ready_for_painter(
        Painter.objects.filter(order__in=owner, parts__type__user=user).distinct()
    ).filter(not_cancelled())
    if jobs.exists():
        return node
    return None
