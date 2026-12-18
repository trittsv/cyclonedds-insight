"""
 * Copyright(c) 2026 Sven Trittler
 *
 * This program and the accompanying materials are made available under the
 * terms of the Eclipse Public License v. 2.0 which is available at
 * http://www.eclipse.org/legal/epl-2.0, or the Eclipse Distribution License
 * v. 1.0 which is available at
 * http://www.eclipse.org/org/documents/edl-v10.php.
 *
 * SPDX-License-Identifier: EPL-2.0 OR BSD-3-Clause
"""

"""OpenSplice announces host and process only on some participants of a process.
The others get them from a participant that shares the first GUID bytes."""

import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication
from cyclonedds.core import Policy, Qos
from cyclonedds.builtin import DcpsParticipant

from dds_access import dds_data
from dds_access.dds_utils import (inferOpenspliceIdentity, isLikelyOpensplice,
                                  getAppName, getHostname, INFERRED_HOSTNAME)
from models import graph_model
from models.participant_model import ParticipantTreeModel, ParticipantTreeNode

DOMAIN = 0

# Two OpenSplice processes, as seen in the field.
A_HOST = "0c76f884-0000-01b9-0000-0001000001c1"
A_1 = "0c76f884-0000-0004-0000-0001000001c1"
A_2 = "0c76f884-0000-007d-0000-0001000001c1"
B_1 = "7dbd7db7-0000-0004-0000-0001000001c1"
CYCLONE_HOST = "01100000-0000-01b9-0000-0001000001c1"
CYCLONE_OTHER = "01100000-0000-0004-0000-0001000001c1"


def participant(key, hostname=None, process=None, userdata=None):
    policies = []
    if hostname:
        policies.append(Policy.Property("__Hostname", hostname))
    if process:
        policies.append(Policy.Property("__ProcessName", process))
        policies.append(Policy.Property("__Pid", "42"))
    if userdata:
        policies.append(Policy.Userdata(data=userdata))
    return SimpleNamespace(key=uuid.UUID(key), qos=Qos(*policies))


class Domain:
    """The participant bookkeeping of DataDomain, without its DDS observer."""

    def __init__(self):
        self.participants = {}

    def add(self, p):
        self.participants[str(p.key)] = p
        return inferOpenspliceIdentity(self.participants, p) if isLikelyOpensplice(p) else []

    def update(self, update):
        # Like DdsData.update_domain_participant; updates only come from OpenSplice.
        p = self.participants[str(update.key)]
        p.qos += update.qos
        return inferOpenspliceIdentity(self.participants, p)

    def remove(self, key):
        del self.participants[key]


class OpenspliceIdentityTest(unittest.TestCase):

    def setUp(self):
        self.identity = Domain()

    def test_member_after_source(self):
        self.identity.add(participant(A_HOST, userdata=b"trittsv-desktop"))
        member = participant(A_1)
        other = participant(B_1)

        self.assertEqual(self.identity.add(member), [])
        self.identity.add(other)

        self.assertEqual(getHostname(member), "trittsv-desktop")
        self.assertEqual(getHostname(other), "Unknown")

    def test_source_after_members(self):
        first, second, other = participant(A_1), participant(A_2), participant(B_1)
        for p in (first, other, second):
            self.identity.add(p)

        changed = self.identity.add(participant(A_HOST, userdata=b"trittsv-desktop"))

        self.assertEqual(changed, [first, second])
        self.assertEqual([getHostname(p) for p in (first, second, other)],
                         ["trittsv-desktop", "trittsv-desktop", "Unknown"])

    def test_process_is_inferred(self):
        member = participant(A_1)
        self.identity.add(member)
        self.identity.add(participant(A_HOST, hostname="trittsv-desktop", process="/opt/app"))

        self.assertEqual((getHostname(member), getAppName(member)), ("trittsv-desktop", "app:42"))

    def test_source_with_host_replaces_source_with_process_only(self):
        member = participant(A_1)
        self.identity.add(member)
        self.identity.add(participant(A_2, process="app"))
        self.assertEqual((getHostname(member), getAppName(member)), ("Unknown", "app:42"))

        changed = self.identity.add(participant(A_HOST, userdata=b"trittsv-desktop"))

        self.assertEqual(changed, [member])
        self.assertEqual((getHostname(member), getAppName(member)), ("trittsv-desktop", "Unknown:Unknown"))

    def test_source_through_update(self):
        # OpenSplice sends the process name in a later CMParticipant update.
        member, later = participant(A_1), participant(A_2)
        self.identity.add(member)
        self.identity.add(later)

        changed = self.identity.update(participant(A_2, process="app"))

        self.assertEqual(changed, [member])
        self.assertEqual(getAppName(member), "app:42")

    def test_inferred_value_is_marked(self):
        member = participant(A_1)
        self.identity.add(participant(A_HOST, userdata=b"trittsv-desktop"))
        self.identity.add(member)

        self.assertEqual(member.qos[Policy.Property(INFERRED_HOSTNAME, "")].value, "trittsv-desktop")
        self.assertIsNone(member.qos[Policy.Property("__Hostname", "")])

    def test_removal(self):
        self.identity.add(participant(A_HOST, userdata=b"trittsv-desktop"))
        self.identity.add(participant(A_1))

        self.identity.remove(A_1)
        self.identity.remove(A_HOST)

        late = participant(A_2)
        self.identity.add(late)
        self.assertEqual(getHostname(late), "Unknown")

    def test_no_effect_on_other_vendors(self):
        other = participant(CYCLONE_OTHER)
        self.identity.add(participant(CYCLONE_HOST, hostname="host", process="app"))
        self.identity.add(other)

        self.assertEqual(getHostname(other), "Unknown")
        self.assertEqual(len(list(other.qos)), 0)


class FakeDdsData(QObject):
    """Stands in for the DdsData singleton, which starts a DDS receiver thread."""
    new_participant_signal = Signal(int, DcpsParticipant)
    removed_participant_signal = Signal(int, str)
    update_participant_signal = Signal(int, DcpsParticipant)
    new_domain_signal = Signal(int)
    removed_domain_signal = Signal(int)
    removed_endpoint_signal = Signal(int, str)
    new_endpoint_signal = Signal(str, int, dds_data.DataEndpoint)
    response_endpoints_by_participant_key_signal = Signal(str, int, dds_data.DataEndpoint)
    response_participants_signal = Signal(str, int, object)
    response_domain_ids_signal = Signal(str, list)
    response_graph_endpoints_signal = Signal(str, int, object)

    def remove_domain(self, domain_id):
        pass

    def add_domain(self, domain_id):
        pass

    def requestEndpointsByParticipantKey(self, request_id, domain_id, key):
        pass

    def requestParticipants(self, request_id):
        pass

    def requestDomainIds(self, request_id):
        pass

    def requestGraphEndpoints(self, request_id, domain_id):
        pass


class ViewsTest(unittest.TestCase):
    """The views get participants the way DdsData sends them: new participant,
    then an update for each member that got its host or process."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.identity = Domain()
        with mock.patch.object(dds_data, "DdsData", FakeDdsData):
            self.tree = ParticipantTreeModel(ParticipantTreeNode(None))
            self.graph = graph_model.GraphModel()
        self.tree.addDomain(DOMAIN)
        self.graph.setDomainId(DOMAIN, False, False)

    def add(self, p):
        changed = self.identity.add(p)
        self.tree.new_participant_slot(DOMAIN, p)
        self.graph.newParticipantSlot(DOMAIN, p)
        for member in changed:
            self.tree.update_participant_slot(DOMAIN, member)
            self.graph.newParticipantSlot(DOMAIN, member)

    def treeGroups(self):
        domain = self.tree.rootItem.childMap[DOMAIN]
        return {host: {app: sorted(a.childMap) for app, a in h.childMap.items()}
                for host, h in domain.childMap.items()}

    def graphNodes(self):
        return {key: sorted(domains[DOMAIN]) for key, domains in self.graph.appNames.items()}

    def test_source_discovered_last(self):
        for p in (participant(A_1), participant(B_1), participant(A_2),
                  participant(A_HOST, userdata=b"trittsv-desktop")):
            self.add(p)

        self.assertEqual(self.treeGroups(), {
            "trittsv-desktop": {"Unknown:Unknown": sorted([A_HOST, A_1, A_2])},
            "Unknown": {"Unknown:Unknown": [B_1]}})
        self.assertEqual(self.graphNodes(), {
            "trittsv-desktop:Unknown:Unknown": sorted([A_HOST, A_1, A_2]),
            "Unknown:Unknown:Unknown": [B_1]})

    def test_source_discovered_first_with_process(self):
        for p in (participant(A_HOST, hostname="trittsv-desktop", process="app"),
                  participant(A_1)):
            self.add(p)

        self.assertEqual(self.treeGroups(), {"trittsv-desktop": {"app:42": sorted([A_HOST, A_1])}})
        self.assertEqual(self.graphNodes(), {"trittsv-desktop:app:42": sorted([A_HOST, A_1])})


if __name__ == "__main__":
    unittest.main()
