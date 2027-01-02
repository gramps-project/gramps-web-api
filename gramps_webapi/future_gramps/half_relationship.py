#
# Gramps Web API - A RESTful API for the Gramps genealogy program
#
# Copyright (C) 2003-2005  Donald N. Allingham
# Copyright (C) 2026       Gramps Development Team
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, see <https://www.gnu.org/licenses/>.
#

"""Describe relatives through half siblings as half.

Backport of https://github.com/gramps-project/gramps/pull/2659 to the
Gramps version currently pinned by Gramps Web API. The methods below are
copied verbatim from that PR and grafted onto
`gramps.gen.relationship.RelationshipCalculator` by `apply_patch`.

Remove this module once the pinned Gramps version contains the fix.
"""

from gramps.gen import relationship
from gramps.gen.const import GRAMPS_LOCALE as glocale
from gramps.gen.lib import Person
from gramps.gen.relationship import (
    _BROTHER_LEVEL,
    _LEVEL_NAME,
    _NEPHEW_LEVEL,
    _NIECE_LEVEL,
    _REMOVED_LEVEL,
    _SIBLING_LEVEL,
    _SISTER_LEVEL,
)

_ = glocale.translation.sgettext

MALE = Person.MALE
FEMALE = Person.FEMALE


class RelationshipCalculator:
    """Methods to be patched into Gramps' RelationshipCalculator."""

    def _add_step(self, template, step, inlaw):
        """
        Fill in one of the english level names.

        "step" goes directly before the name of the relative, "half" before
        the whole relationship: "great stepgranduncle", but "half great
        granduncle".
        """
        if step != self.HALF:
            return template % {"step": step, "inlaw": inlaw}
        rel_str = template % {"step": "", "inlaw": inlaw}
        return ("half %s" if " " in rel_str else "half-%s") % rel_str

    def _get_aunt(self, level, step="", inlaw=""):
        """
        Internal english method to create relation string
        """
        if level > len(_SISTER_LEVEL) - 1:
            return self.DIST_AUNT % {"step": step, "inlaw": inlaw}
        else:
            return self._add_step(_SISTER_LEVEL[level], step, inlaw)

    def _get_uncle(self, level, step="", inlaw=""):
        """
        Internal english method to create relation string
        """
        if level > len(_BROTHER_LEVEL) - 1:
            return self.DIST_UNCLE % {"step": step, "inlaw": inlaw}
        else:
            return self._add_step(_BROTHER_LEVEL[level], step, inlaw)

    def _get_nephew(self, level, step="", inlaw=""):
        """
        Internal english method to create relation string
        """
        if level > len(_NEPHEW_LEVEL) - 1:
            return self.DIST_NEPHEW % {"step": step, "inlaw": inlaw}
        else:
            return self._add_step(_NEPHEW_LEVEL[level], step, inlaw)

    def _get_niece(self, level, step="", inlaw=""):
        """
        Internal english method to create relation string
        """
        if level > len(_NIECE_LEVEL) - 1:
            return self.DIST_NIECE % {"step": step, "inlaw": inlaw}
        else:
            return self._add_step(_NIECE_LEVEL[level], step, inlaw)

    def _get_cousin(self, level, removed, dir="", step="", inlaw=""):
        """
        Internal english method to create relation string
        """
        half = ""
        if step == self.HALF:
            # "half first cousin", not "first half-cousin"
            half = "half "
            step = ""
        if removed == 0 and level < len(_LEVEL_NAME):
            return "%s%s %scousin%s" % (half, _LEVEL_NAME[level], step, inlaw)
        elif removed > len(_REMOVED_LEVEL) - 1 or level > len(_LEVEL_NAME) - 1:
            return "distant %srelative%s" % (step, inlaw)
        else:
            return "%s%s %scousin%s%s%s" % (
                half,
                _LEVEL_NAME[level],
                step,
                inlaw,
                _REMOVED_LEVEL[removed],
                dir,
            )

    def _get_sibling(self, level, step="", inlaw=""):
        """
        Internal english method to create relation string
        """
        if level < len(_SIBLING_LEVEL):
            return self._add_step(_SIBLING_LEVEL[level], step, inlaw)
        else:
            return self.DIST_SIB % {"step": step, "inlaw": inlaw}

    def is_half_relation(self, reltocommon_a, reltocommon_b):
        """
        Return True if the paths of two people to their common ancestor or
        common family meet in only one birth parent, as for half siblings and
        their descendants.

        Paths to a single parent are also what a family with only one known
        parent gives. Use :meth:`resolve_half_relation` first to tell the two
        apart.
        """
        if not reltocommon_a or not reltocommon_b:
            # one person descends from the other
            return False
        birth_parents = {
            self.REL_MOTHER: {self.REL_MOTHER},
            self.REL_FATHER: {self.REL_FATHER},
            self.REL_FAM_BIRTH: {self.REL_MOTHER, self.REL_FATHER},
            self.REL_FAM_BIRTH_MOTH_ONLY: {self.REL_MOTHER},
            self.REL_FAM_BIRTH_FATH_ONLY: {self.REL_FATHER},
        }
        shared = birth_parents.get(reltocommon_a[-1], set()) & birth_parents.get(
            reltocommon_b[-1], set()
        )
        return len(shared) == 1

    def resolve_half_relation(self, db, orig, other, relation):
        """
        Return the paths of orig and other to their common ancestor, for use
        in :meth:`get_single_relationship_string`.

        If the paths meet in one parent, but the two children of that parent
        they go through are not known to be half siblings, for example because
        the other parent is not recorded, the paths are changed to end in a
        common family, so that the relationship is not described as half.

        :param relation: an entry of the list returned by
                         :meth:`collapse_relations`, for orig and other
        :returns: the path of orig and the path of other
        :rtype: tuple(str, str)
        """
        _rank, _common, rel_orig, fam_orig, rel_other, fam_other = relation
        if not self.is_half_relation(rel_orig, rel_other):
            return rel_orig, rel_other
        child_orig = self._get_child_on_path(db, orig, rel_orig, fam_orig)
        child_other = self._get_child_on_path(db, other, rel_other, fam_other)
        if (
            child_orig
            and child_other
            and self.get_sibling_type(db, child_orig, child_other)
            in (self.HALF_SIB_MOTHER, self.HALF_SIB_FATHER)
        ):
            return rel_orig, rel_other
        return (
            rel_orig[:-1] + self.REL_FAM_BIRTH,
            rel_other[:-1] + self.REL_FAM_BIRTH,
        )

    def _get_child_on_path(self, db, person, rel_str, rel_fam):
        """
        Follow a path to a common ancestor up to the last person before the
        ancestor. Return None if the path cannot be followed.
        """
        for step, fam in zip(rel_str[:-1], rel_fam):
            if isinstance(fam, list):
                # the same parent through several families
                fam = fam[0]
            # numbered as in __apply_filter, which skips families that do not
            # have the person as a child
            families = []
            for handle in person.get_parent_family_handle_list():
                family = db.get_family_from_handle(handle)
                if family and any(
                    ref.ref == person.handle for ref in family.get_child_ref_list()
                ):
                    families.append(family)
            if fam is None or fam >= len(families):
                return None
            if step in (self.REL_FATHER, self.REL_FATHER_NOTBIRTH):
                parent_handle = families[fam].get_father_handle()
            else:
                parent_handle = families[fam].get_mother_handle()
            person = db.get_person_from_handle(parent_handle) if parent_handle else None
            if person is None:
                return None
        return person

    def get_one_relationship(
        self, db, orig_person, other_person, extra_info=False, olocale=glocale
    ):
        """
        Returns a string representing the most relevant relationship between
        the two people. If extra_info = True, extra information is returned:
        (relation_string, distance_common_orig, distance_common_other)

        If olocale is passed in (a GrampsLocale) that language will be used.

        :param olocale: allow selection of the relationship language
        :type olocale: a GrampsLocale instance
        """
        self._locale = olocale
        stop = False
        if orig_person is None:
            rel_str = _("undefined")
            stop = True

        if not stop and orig_person.get_handle() == other_person.get_handle():
            rel_str = ""
            stop = True

        if not stop:
            is_spouse = self.is_spouse(db, orig_person, other_person)
            if is_spouse:
                rel_str = is_spouse
                stop = True

        if stop:
            if extra_info:
                return (rel_str, -1, -1)
            else:
                return rel_str

        data, msg = self.get_relationship_distance_new(
            db,
            orig_person,
            other_person,
            all_dist=True,
            all_families=True,
            only_birth=False,
        )
        if data[0][0] == -1:
            if extra_info:
                return ("", -1, -1)
            else:
                return ""

        data = self.collapse_relations(data)

        # most relevant relationship is a birth family relation of lowest rank
        databest = [data[0]]
        rankbest = data[0][0]
        for rel in data:
            # data is sorted on rank
            if rel[0] == rankbest:
                databest.append(rel)
        rel = databest[0]
        dist_orig = len(rel[2])
        dist_other = len(rel[4])
        if len(databest) == 1:
            birth = self.only_birth(rel[2]) and self.only_birth(rel[4])
            if dist_orig == dist_other == 1:
                rel_str = self.get_sibling_relationship_string(
                    self.get_sibling_type(db, orig_person, other_person),
                    orig_person.get_gender(),
                    other_person.get_gender(),
                )
            else:
                rel_orig, rel_other = self.resolve_half_relation(
                    db, orig_person, other_person, rel
                )
                rel_str = self.get_single_relationship_string(
                    dist_orig,
                    dist_other,
                    orig_person.get_gender(),
                    other_person.get_gender(),
                    rel_orig,
                    rel_other,
                    only_birth=birth,
                    in_law_a=False,
                    in_law_b=False,
                )
        else:
            order = [
                self.REL_FAM_BIRTH,
                self.REL_FAM_BIRTH_MOTH_ONLY,
                self.REL_FAM_BIRTH_FATH_ONLY,
                self.REL_MOTHER,
                self.REL_FATHER,
                self.REL_SIBLING,
                self.REL_FAM_NONBIRTH,
                self.REL_MOTHER_NOTBIRTH,
                self.REL_FATHER_NOTBIRTH,
            ]
            orderbest = order.index(self.REL_MOTHER)
            for relother in databest:
                relbirth = self.only_birth(rel[2]) and self.only_birth(rel[4])
                if relother[2] == "" or relother[4] == "":
                    # direct relation, take that
                    rel = relother
                    break
                if (
                    not relbirth
                    and self.only_birth(relother[2])
                    and self.only_birth(relother[4])
                ):
                    # birth takes precedence
                    rel = relother
                    continue
                if (
                    order.index(relother[2][-1]) < order.index(rel[2][-1])
                    and order.index(relother[2][-1]) < orderbest
                ):
                    rel = relother
                    continue
                if (
                    order.index(relother[4][-1]) < order.index(rel[4][-1])
                    and order.index(relother[4][-1]) < orderbest
                ):
                    rel = relother
                    continue
                if (
                    order.index(rel[2][-1]) < orderbest
                    or order.index(rel[4][-1]) < orderbest
                ):
                    # keep the good one
                    continue
                if order.index(relother[2][-1]) < order.index(rel[2][-1]):
                    rel = relother
                    continue
                if order.index(relother[2][-1]) == order.index(
                    rel[2][-1]
                ) and order.index(relother[4][-1]) < order.index(rel[4][-1]):
                    rel = relother
                    continue
            dist_orig = len(rel[2])
            dist_other = len(rel[4])
            birth = self.only_birth(rel[2]) and self.only_birth(rel[4])
            if dist_orig == dist_other == 1:
                rel_str = self.get_sibling_relationship_string(
                    self.get_sibling_type(db, orig_person, other_person),
                    orig_person.get_gender(),
                    other_person.get_gender(),
                )
            else:
                rel_orig, rel_other = self.resolve_half_relation(
                    db, orig_person, other_person, rel
                )
                rel_str = self.get_single_relationship_string(
                    dist_orig,
                    dist_other,
                    orig_person.get_gender(),
                    other_person.get_gender(),
                    rel_orig,
                    rel_other,
                    only_birth=birth,
                    in_law_a=False,
                    in_law_b=False,
                )
        if extra_info:
            return (rel_str, dist_orig, dist_other)
        else:
            return rel_str

    def get_all_relationships(self, db, orig_person, other_person):
        """
        Return a tuple, of which the first entry is a list with all
        relationships in text, and the second a list of lists of all common
        ancestors that have that text as relationship
        """
        relstrings = []
        commons = {}
        if orig_person is None:
            return ([], [])

        if orig_person.get_handle() == other_person.get_handle():
            return ([], [])

        is_spouse = self.is_spouse(db, orig_person, other_person)
        if is_spouse:
            relstrings.append(is_spouse)
            commons[is_spouse] = []

        data, msg = self.get_relationship_distance_new(
            db,
            orig_person,
            other_person,
            all_dist=True,
            all_families=True,
            only_birth=False,
        )
        if data[0][0] != -1:
            data = self.collapse_relations(data)
            for rel in data:
                rel2 = rel[2]
                rel4 = rel[4]
                rel1 = rel[1]
                dist_orig = len(rel[2])
                dist_other = len(rel[4])
                if rel[2] and rel[2][-1] == self.REL_SIBLING:
                    rel2 = rel2[:-1] + self.REL_FAM_BIRTH
                    dist_other += 1
                    rel4 = rel4 + self.REL_FAM_BIRTH
                    rel1 = None
                birth = self.only_birth(rel2) and self.only_birth(rel4)
                if dist_orig == dist_other == 1:
                    rel_str = self.get_sibling_relationship_string(
                        self.get_sibling_type(db, orig_person, other_person),
                        orig_person.get_gender(),
                        other_person.get_gender(),
                    )
                else:
                    rel2, rel4 = self.resolve_half_relation(
                        db,
                        orig_person,
                        other_person,
                        (rel[0], rel1, rel2, rel[3], rel4, rel[5]),
                    )
                    rel_str = self.get_single_relationship_string(
                        dist_orig,
                        dist_other,
                        orig_person.get_gender(),
                        other_person.get_gender(),
                        rel2,
                        rel4,
                        only_birth=birth,
                        in_law_a=False,
                        in_law_b=False,
                    )
                if rel_str not in relstrings:
                    relstrings.append(rel_str)
                    if rel1:
                        commons[rel_str] = rel1
                    else:
                        # unknown parent eg
                        commons[rel_str] = []
                else:
                    if rel1:
                        commons[rel_str].extend(rel1)
        # construct the return tupply, relstrings is ordered on rank automatic
        common_list = []
        for rel_str in relstrings:
            common_list.append(commons[rel_str])
        return (relstrings, common_list)

    def get_single_relationship_string(
        self,
        Ga,
        Gb,
        gender_a,
        gender_b,
        reltocommon_a,
        reltocommon_b,
        only_birth=True,
        in_law_a=False,
        in_law_b=False,
    ):
        """
        Provide a string that describes the relationsip between a person, and
        another person. E.g. "grandparent" or "child".

        To be used as: 'person b is the grandparent of a', this will be in
        translation string:  'person b is the %(relation)s of a'

        Note that languages with gender should add 'the' inside the
        translation, so eg in french:  'person b est %(relation)s de a'
        where relation will be here: le grandparent

        Ga and Gb can be used to mathematically calculate the relationship.

        .. seealso::
            https://en.wikipedia.org/wiki/Cousin#Mathematical_definitions

        Some languages need to know the specific path to the common ancestor.
        Those languages should use reltocommon_a and reltocommon_b which is
        a string like 'mfmf'.

        The possible string codes are:

        =======================  ===========================================
        Code                     Description
        =======================  ===========================================
        REL_MOTHER               # going up to mother
        REL_FATHER               # going up to father
        REL_MOTHER_NOTBIRTH      # going up to mother, not birth relation
        REL_FATHER_NOTBIRTH      # going up to father, not birth relation
        REL_FAM_BIRTH            # going up to family (mother and father)
        REL_FAM_NONBIRTH         # going up to family, not birth relation
        REL_FAM_BIRTH_MOTH_ONLY  # going up to fam, only birth rel to mother
        REL_FAM_BIRTH_FATH_ONLY  # going up to fam, only birth rel to father
        =======================  ===========================================

        Prefix codes are stripped, so REL_FAM_INLAW_PREFIX is not present.
        If the relation starts with the inlaw of the person a, then 'in_law_a'
        is True, if it starts with the inlaw of person b, then 'in_law_b' is
        True.

        Also REL_SIBLING (# going sideways to sibling (no parents)) is not
        passed to this routine. The collapse_relations changes this to a
        family relation.

        Hence, calling routines should always strip REL_SIBLING and
        REL_FAM_INLAW_PREFIX before calling get_single_relationship_string()
        Note that only_birth=False, means that in the reltocommon one of the
        NOTBIRTH specifiers is present.

        The REL_FAM identifiers mean that the relation is not via a common
        ancestor, but via a common family (note that that is not possible for
        direct descendants or direct ancestors!). If the relation to one of the
        parents in that common family is by birth, then 'only_birth' is not
        set to False. The only_birth() method is normally used for this.

        :param Ga: The number of generations between the main person and the
                   common ancestor.
        :type Ga: int
        :param Gb: The number of generations between the other person and the
                   common ancestor.
        :type Gb: int
        :param gender_a: gender of person a
        :type gender_a: int gender
        :param gender_b: gender of person b
        :type gender_b: int gender
        :param reltocommon_a: relation path to common ancestor or common
                              Family for person a.
                              Note that length = Ga
        :type reltocommon_a: str
        :param reltocommon_b: relation path to common ancestor or common
                              Family for person b.
                              Note that length = Gb
        :type reltocommon_b: str
        :param in_law_a:  True if path to common ancestors is via the partner
                          of person a
        :type in_law_a: bool
        :param in_law_b: True if path to common ancestors is via the partner
                         of person b
        :type in_law_b: bool
        :param only_birth: True if relation between a and b is by birth only
                           False otherwise
        :type only_birth: bool
        :returns: A string describing the relationship between the two people
        :rtype: str

        .. note:: 1. the self.REL_SIBLING should not be passed to this routine,
                     so we should not check on it. All other self.
                  2. for better determination of siblings, use if Ga=1=Gb
                     get_sibling_relationship_string
        """
        if not only_birth:
            step = self.STEP
        elif self.is_half_relation(reltocommon_a, reltocommon_b):
            step = self.HALF
        else:
            step = ""

        if in_law_a or in_law_b:
            inlaw = self.INLAW
        else:
            inlaw = ""

        rel_str = "distant %srelative%s" % (step, inlaw)

        if Ga == 0:
            # b is descendant of a
            if Gb == 0:
                rel_str = "same person"
            elif gender_b == MALE:
                rel_str = self._get_son(Gb, step, inlaw)
            elif gender_b == FEMALE:
                rel_str = self._get_daughter(Gb, step, inlaw)
            else:
                rel_str = self._get_child_unknown(Gb, step, inlaw)
        elif Gb == 0:
            # b is parents/grand parent of a
            if gender_b == MALE:
                rel_str = self._get_father(Ga, step, inlaw)
            elif gender_b == FEMALE:
                rel_str = self._get_mother(Ga, step, inlaw)
            else:
                rel_str = self._get_parent_unknown(Ga, step, inlaw)
        elif Gb == 1:
            # b is sibling/aunt/uncle of a
            if gender_b == MALE:
                rel_str = self._get_uncle(Ga, step, inlaw)
            elif gender_b == FEMALE:
                rel_str = self._get_aunt(Ga, step, inlaw)
            else:
                rel_str = self._get_sibling(Ga, step, inlaw)
        elif Ga == 1:
            # b is niece/nephew of a
            if gender_b == MALE:
                rel_str = self._get_nephew(Gb - 1, step, inlaw)
            elif gender_b == FEMALE:
                rel_str = self._get_niece(Gb - 1, step, inlaw)
            elif Gb < len(_NIECE_LEVEL) and Gb < len(_NEPHEW_LEVEL):
                rel_str = "%s or %s" % (
                    self._get_nephew(Gb - 1, step, inlaw),
                    self._get_niece(Gb - 1, step, inlaw),
                )
            else:
                rel_str = "distant %snephews/nieces%s" % (step, inlaw)
        elif Ga == Gb:
            # a and b cousins in the same generation
            rel_str = self._get_cousin(Ga - 1, 0, dir="", step=step, inlaw=inlaw)
        elif Ga > Gb:
            # These are cousins in different generations with the second person
            # being in a higher generation from the common ancestor than the
            # first person.
            rel_str = self._get_cousin(
                Gb - 1, Ga - Gb, dir=" (up)", step=step, inlaw=inlaw
            )
        elif Gb > Ga:
            # These are cousins in different generations with the second person
            # being in a lower generation from the common ancestor than the
            # first person.
            rel_str = self._get_cousin(
                Ga - 1, Gb - Ga, dir=" (down)", step=step, inlaw=inlaw
            )
        return rel_str


_PATCHED_METHODS = [
    "_add_step",
    "_get_aunt",
    "_get_uncle",
    "_get_nephew",
    "_get_niece",
    "_get_cousin",
    "_get_sibling",
    "is_half_relation",
    "resolve_half_relation",
    "_get_child_on_path",
    "get_one_relationship",
    "get_all_relationships",
    "get_single_relationship_string",
]


def apply_patch() -> None:
    """Patch Gramps' RelationshipCalculator, unless it already has the fix."""
    target = relationship.RelationshipCalculator
    if hasattr(target, "resolve_half_relation"):
        return
    for name in _PATCHED_METHODS:
        setattr(target, name, RelationshipCalculator.__dict__[name])
