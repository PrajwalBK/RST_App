"""Normalized sensor interfaces. No unverified IO Master protocol is implemented."""
from typing import Protocol
from backend.schemas import Observation, SensorReading


class SensorAdapter(Protocol):
    def read(self) -> Observation: ...
    def close(self) -> None: ...


class SimulatedUC30:
    source = 'sim-uc30'

    def __init__(self):
        self.distance_mm = 2000

    def read(self):
        return Observation(source=self.source, kind='sensor', payload=SensorReading(
            model='UC30-21416B (simulator)', value=self.distance_mm, unit='mm').model_dump())

    def close(self):
        pass


class SimulatedIME12:
    source = 'sim-ime12'

    def read(self):
        return Observation(source=self.source, kind='sensor', payload=SensorReading(
            model='IME12-08NPSZC0S (simulator)', value=True, unit='digital').model_dump())

    def close(self):
        pass


class IOMasterAdapter:
    def __init__(self, **configuration):
        raise NotImplementedError('IO Master model, protocol, process-data mapping and wiring approval required')


class SimulatedEvidence:
    """Synthetic scenario signals, NOT mappings for the actual SICK devices."""
    def __init__(self):
        self.loaded = False

    def read_all(self):
        return [Observation(source=source, kind='sensor', payload=SensorReading(
            model='Scenario-only signal', value=value, unit=unit).model_dump())
            for source, value, unit in [('sim-lock', self.loaded, 'digital'),
                                       ('sim-load', 20_000 if self.loaded else 0, 'kg')]]
