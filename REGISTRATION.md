# COKE registration overview

COKE is a locally deployed firewall for tool-using AI agents. In a dummy grievance-desk scenario, an assistant reads petitions, looks up records and proposes replies. A policy gateway checks each proposed tool call against the clerk's authorized task before the tool runs.

The prototype demonstrates prompt injection through untrusted documents and measures unauthorized effects and normal task completion in isolated dummy environments. A Raspberry Pi can host the gateway and provide a physical approval interface. Local model inference may run on a companion computer.

Our planned demonstration compares the same attack with and without the guard, displays the tool-call decision, and invites judges to try their own input. The design combines task-specific permissions, trusted recipient references and human review for eligible exceptions.

This is a prototype under development. Its effectiveness, hardware deployment and offline performance depend on implementation and testing. We will report measured results and limitations rather than claim immunity to prompt injection.
