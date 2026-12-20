"""
Discrete Reaching assessment window.

Guides the user from a bottom 'Home' position to 75% workspace targets.
Requires a 3-second hold at each target.

Author: Sivakumar Balasubramanian
Date: 23 February 2026
Email: siva82kb@gmail.com
"""

from enum import Enum
import time
from PySide6.QtCore import Qt, QTimer
from assessment_base import BaseAssessmentWindow, AromAssessState
from mars_arom_data import MarsArom
from discrete_reach_data import DiscreteReachData, DiscreteReachTarget
from discrete_reach_summary import DiscreteReachSummaryWidget, TrialResultCard, compute_reach_metrics


class DiscreteReachState(Enum):
    """Discrete reaching assessment state machine."""
    INACTIVE = 0
    INIT = 1
    MOVING_TO_HOME = 2
    IN_HOME = 3
    MOVING_TO_TARGET = 4
    IN_TARGET = 5
    HOLD_STABILIZING = 6
    HOLDING = 7
    TARGET_COMPLETE = 8
    ALL_DONE = 9
    SHOWING_RESULT = 10  # per-trial result box on screen, waiting for the MARS button


class AssessmentDiscreteReachWindow(BaseAssessmentWindow):
    """Discrete Reaching assessment window."""

    # Constants
    TARGET_SIZE = 0.03  # meters (3 cm)
    TARGET_TOLERANCE = TARGET_SIZE * 0.5
    HOLD_TIME = 1.0  # seconds
    TRIGGER_STAY_TIME = 1.0  # stay in target for 1s to trigger
    POST_TARGET_DELAY_MS = 500  # ms before returning to home
    FINAL_HOME_DELAY_MS = 500  # ms before final home reach
    TARGET_TIMEOUT = 8.0  # seconds to reach a peak target before auto-advancing


    @property
    def movement_type(self) -> str:
        """Assessment type name."""
        return "DiscreteReaching"

    def __init__(self, mars, patient_id=None, time_point="A0", is_demo=False, session_subdir=None, parent=None, limb="RIGHT"):
        self.dr_state = DiscreteReachState.INACTIVE
        self.dr_data = None
        self.current_peak_index = 0
        self.holding_start_time = 0.0
        self.stay_in_target_start_time = 0.0
        self.reach_start_time = 0.0  # clock for the 8s peak-target reach timeout
        self.timed_out_targets = set()  # (index, target) pairs that timed out
        self.target_trial_counts = {t: 0 for t in DiscreteReachTarget}
        self.last_tracked_target = DiscreteReachTarget.NONE

        self._pending_next = None  # transition to run once the trial result card is dismissed
        self.trial_card = None     # full-window per-trial result card (while shown)
        super().__init__(mars, patient_id, time_point, is_demo, session_subdir, parent, limb)
        self.canvas.instruction_text = "Discrete Reaching: Press robot button to begin"

        # Load latest MLAP to initialize targets (same patient + limb)
        mlap_arom = MarsArom.find_latest_assessment("MLAP", patient_id=self.patient_id, limb=self.limb)
        if mlap_arom:
            self.dr_data = DiscreteReachData(self.patient_id, self.time_point, self.is_demo, self.limb)
            self.dr_data.initialize_from_mlap(mlap_arom)
            self.canvas.discrete_reach_targets = self.dr_data.target_positions
            # Also keep the MLAP quadrilateral visible
            self.canvas.current_arom = mlap_arom
            print(f"Initialized targets from latest MLAP assessment for patient {self.patient_id}")
        else:
            print("No MLAP assessment found. Calibration required.")
            self.canvas.instruction_text = "ERROR: No MLAP data found. Please complete MLAP assessment first."

    def on_start_assessment(self):
        """Initialize discrete reaching assessment."""
        if self.dr_data is None:
            # Try reloading MLAP if it was missing initially
            mlap_arom = MarsArom.find_latest_assessment("MLAP", patient_id=self.patient_id, limb=self.limb)
            if mlap_arom:
                self.dr_data = DiscreteReachData(self.patient_id, self.time_point, self.is_demo, self.limb)
                self.dr_data.initialize_from_mlap(mlap_arom)
                self.canvas.discrete_reach_targets = self.dr_data.target_positions
                self.canvas.current_arom = mlap_arom
            else:
                return
            
        self.dr_data.start_assessment()
        self.dr_state = DiscreteReachState.INIT
        self.current_peak_index = 0
        
        # Generate randomized sequence of 12 targets (4 of each)
        import random
        base_sequence = [
            DiscreteReachTarget.TOP,
            DiscreteReachTarget.LEFT,
            DiscreteReachTarget.RIGHT
        ] * 4
        random.shuffle(base_sequence)
        self.peak_sequence = base_sequence
        self.reach_start_time = 0.0
        self.timed_out_targets = set()

        self.canvas.discrete_reach_state = self.dr_state
        self.canvas.completed_discrete_targets = set()
        self.canvas.dr_is_in_target = False  # Track if currently within radius
        self.canvas.dr_targets_total = len(self.peak_sequence)
        self.canvas.dr_targets_remaining = len(self.peak_sequence)
        
        # UI configuration
        self.recalibrate_btn.setVisible(False)
        self.save_btn.setText("Complete Assessment")
        # Reuse save_btn for "Complete"
        try:
            self.save_btn.clicked.disconnect()
        except:
            pass
        self.save_btn.clicked.connect(self.save_and_close)
        self.save_btn.setVisible(False)

        print("Discrete reaching assessment started")

    def run_dr_state_machine(self):
        """Run discrete reaching assessment state machine logic."""
        if self.dr_state == DiscreteReachState.INACTIVE or self.mars is None:
            return

        # Keep the side-panel count in sync (includes the target in progress).
        self.canvas.dr_targets_remaining = max(0, len(self.peak_sequence) - self.current_peak_index)

        _, y, z = self.mars.ep_pos_in_plane

        if self.dr_state == DiscreteReachState.MOVING_TO_HOME:
            home_pos = self.dr_data.target_positions[DiscreteReachTarget.HOME]
            if self._is_at_pos(y, z, home_pos):
                self.canvas.dr_is_in_target = True
                if self.stay_in_target_start_time == 0:
                    self.stay_in_target_start_time = time.time()
                
                elapsed = time.time() - self.stay_in_target_start_time
                if elapsed >= self.TRIGGER_STAY_TIME:
                    self.dr_state = DiscreteReachState.HOLD_STABILIZING
                    self.stay_in_target_start_time = 0.0
                    self.canvas.current_discrete_reach_target = DiscreteReachTarget.HOME
                    self.canvas.discrete_reach_state = self.dr_state
                    self.canvas.dr_is_in_target = False  # Handled by HOLD state
                else:
                    self.canvas.instruction_text = f"Stay in Home... {(self.TRIGGER_STAY_TIME - elapsed):.1f}s"
            else:
                self.canvas.dr_is_in_target = False
                self.stay_in_target_start_time = 0.0
                self.canvas.instruction_text = "Return to Home position."

        elif self.dr_state == DiscreteReachState.MOVING_TO_TARGET:
            target = self.peak_sequence[self.current_peak_index]
            target_pos = self.dr_data.target_positions[target]
            at_pos = self._is_at_pos(y, z, target_pos)

            # Start the reach clock on first frame in this state.
            if self.reach_start_time == 0:
                self.reach_start_time = time.time()

            # 8s timeout applies only while still outside the target (reaching
            # phase). Once inside, the patient is allowed to finish the 1s stay.
            if not at_pos and time.time() - self.reach_start_time >= self.TARGET_TIMEOUT:
                self._handle_target_timeout()
                return

            if at_pos:
                self.canvas.dr_is_in_target = True
                if self.stay_in_target_start_time == 0:
                    self.stay_in_target_start_time = time.time()

                elapsed = time.time() - self.stay_in_target_start_time
                if elapsed >= self.TRIGGER_STAY_TIME:
                    self.dr_state = DiscreteReachState.HOLD_STABILIZING
                    self.stay_in_target_start_time = 0.0
                    self.reach_start_time = 0.0  # reached in time; clear reach clock
                    self.canvas.discrete_reach_state = self.dr_state
                    self.canvas.dr_is_in_target = False  # Handled by HOLD state
                else:
                    target_name = self._get_display_target_name(target)
                    self.canvas.instruction_text = f"Stay in {target_name}... {(self.TRIGGER_STAY_TIME - elapsed):.1f}s"
            else:
                self.canvas.dr_is_in_target = False
                self.stay_in_target_start_time = 0.0
                target_name = self._get_display_target_name(target)
                self.canvas.instruction_text = f"Reach to {target_name} target."

        elif self.dr_state == DiscreteReachState.HOLD_STABILIZING:
            # Short delay or check if within target before starting timer
            target = self.canvas.current_discrete_reach_target
            target_pos = self.dr_data.target_positions[target]
            
            if self._is_at_pos(y, z, target_pos):
                self.dr_state = DiscreteReachState.HOLDING
                self.holding_start_time = time.time()
                self.dr_data.start_target_recording(target)
                self.canvas.discrete_reach_state = self.dr_state
            else:
                target_name = self._get_display_target_name(target)
                self.canvas.instruction_text = f"Keep within {target_name} to hold."

        elif self.dr_state == DiscreteReachState.HOLDING:
            # Holding at either Home or Peak target
            target = self.canvas.current_discrete_reach_target
            target_pos = self.dr_data.target_positions[target]
            
            if not self._is_at_pos(y, z, target_pos):
                # Moved out of target - recording stopped, go back to moving
                self.dr_data.stop_target_recording(completed=False)
                self.canvas.countdown_timer = None
                if target == DiscreteReachTarget.HOME:
                    self.dr_state = DiscreteReachState.MOVING_TO_HOME
                else:
                    self.dr_state = DiscreteReachState.MOVING_TO_TARGET
                
                self.canvas.discrete_reach_state = self.dr_state
                target_name = self._get_display_target_name(target)
                self.canvas.instruction_text = f"Moved out! Return to {target_name}."
                return

            # Record data point
            row_dict = self._get_current_raw_data_row(
                y, z, 
                game_state=self.dr_state.value,
                state_name=f"{self.dr_state.name}_{target.name}"
            )
            self.dr_data.add_data_point(y, z, row_dict)

            # Check hold duration
            elapsed = time.time() - self.holding_start_time
            remaining = self.HOLD_TIME - elapsed
            
            if remaining > 0:
                self.canvas.countdown_timer = remaining
                target_name = self._get_display_target_name(target)
                self.canvas.instruction_text = f"Holding {target_name}... ({int(remaining + 0.9)}s)"
            else:
                # Hold complete
                self.canvas.countdown_timer = None
                self.dr_data.stop_target_recording(completed=True)
                
                if target == DiscreteReachTarget.HOME:
                    # Home hold complete -> move to current peak or finish
                    if self.current_peak_index >= len(self.peak_sequence):
                        # Final home hold complete
                        self.dr_state = DiscreteReachState.ALL_DONE
                        self.canvas.discrete_reach_state = self.dr_state
                        self.canvas.instruction_text = "Assessment finished! Save the result or redo the assessment."
                        self.redo_btn.setVisible(True)
                        self.save_btn.setVisible(True)
                        self._show_summary()
                        print("Discrete Reaching assessment finished.")
                    else:
                        peak_target = self.peak_sequence[self.current_peak_index]
                        self.dr_state = DiscreteReachState.MOVING_TO_TARGET
                        self.canvas.current_discrete_reach_target = peak_target
                        self.canvas.discrete_reach_state = self.dr_state
                        target_name = self._get_display_target_name(peak_target)
                        self.canvas.instruction_text = f"Home hold complete! Reach to {target_name}."
                else:
                    # Peak target hold complete
                    self.canvas.completed_discrete_targets.add(target)
                    print(f"Completed {target.name} ({self.current_peak_index + 1}/{len(self.peak_sequence)})")
                    
                    # Show this trial's result; the MARS button then continues with
                    # either the final Home return (last target) or the next target.
                    if self.current_peak_index + 1 >= len(self.peak_sequence):
                        self._show_trial_result(self.transition_to_final_home)
                    else:
                        self._show_trial_result(self.auto_transition_after_hold)

    def _is_at_pos(self, y: float, z: float, target_pos: tuple) -> bool:
        """Check if current position is within tolerance of target."""
        if target_pos is None: return False
        dy = abs(y - target_pos[0])
        dz = abs(z - target_pos[1])
        return dy < self.TARGET_TOLERANCE and dz < self.TARGET_TOLERANCE

    def _handle_target_timeout(self):
        """Peak target not reached within TARGET_TIMEOUT: drop it, tag the data,
        and return to Home before presenting the next target.

        Reuses the normal post-hold flow (TARGET_COMPLETE -> Home -> next), but
        the target is recorded as a timeout instead of a completed reach.
        """
        target = self.peak_sequence[self.current_peak_index]
        print(f"[DR] TIMEOUT on {target.name} "
              f"({self.current_peak_index + 1}/{len(self.peak_sequence)})")

        self.reach_start_time = 0.0
        self.stay_in_target_start_time = 0.0
        self.canvas.dr_is_in_target = False
        self.canvas.countdown_timer = None
        self.timed_out_targets.add((self.current_peak_index, target))

        # Explicit TIMEOUT_<TARGET> marker row so analysis can separate reached
        # from missed targets.
        if self.mars is not None and self.dr_data is not None:
            _, y, z = self.mars.ep_pos_in_plane
            row = self._get_current_raw_data_row(
                y, z,
                game_state=self.dr_state.value,
                state_name=f"TIMEOUT_{target.name}"
            )
            row["Target"] = target.name
            row["Trial_Number"] = self.target_trial_counts.get(target, "")
            self.dr_data.add_raw_data_point(row)
            self.dr_data.add_summary_point(row)

        # Show a "missed" result box; the MARS button then continues (last target
        # still returns Home once to finish the loop).
        if self.current_peak_index + 1 >= len(self.peak_sequence):
            self._show_trial_result(self.transition_to_final_home)
        else:
            self._show_trial_result(self.auto_transition_after_hold)

    def _show_trial_result(self, next_step):
        """Pause after a trial: show its result card until the MARS button is released.

        ``next_step`` is the transition to run afterwards. If the trial's metrics
        can't be matched to the current target, skip the box rather than stall.
        """
        reaches = compute_reach_metrics(self.dr_data, self.TARGET_TOLERANCE)["reaches"]
        current = self.peak_sequence[self.current_peak_index]
        if not reaches or reaches[-1]["target"] != current:
            next_step()
            return

        total = len(self.peak_sequence)
        number = self.current_peak_index + 1
        labels = {t: self._get_display_target_name(t)
                  for t in (DiscreteReachTarget.TOP, DiscreteReachTarget.LEFT, DiscreteReachTarget.RIGHT)}
        home = self.dr_data.target_positions[DiscreteReachTarget.HOME]

        self._pending_next = next_step
        self.dr_state = DiscreteReachState.SHOWING_RESULT
        self.canvas.discrete_reach_state = self.dr_state
        self.canvas.countdown_timer = None
        self.canvas.dr_is_in_target = False
        self.canvas.instruction_text = f"Trial {number} of {total} done. Press the MARS button to continue."

        # Full-window card: replaces the canvas until the MARS button is pressed.
        self._hide_trial_card()
        self.trial_card = TrialResultCard(reaches[-1], number, total, labels, home, self.limb == "RIGHT")
        layout = self.centralWidget().layout()
        layout.insertWidget(layout.indexOf(self.canvas), self.trial_card, 1)
        self.canvas.setVisible(False)

    def _hide_trial_card(self):
        """Remove the per-trial result card (if shown) and bring the canvas back."""
        if self.trial_card is not None:
            self.centralWidget().layout().removeWidget(self.trial_card)
            self.trial_card.deleteLater()
            self.trial_card = None
        self.canvas.setVisible(True)

    def _continue_after_result(self):
        """Close the trial result card and run the transition that was waiting."""
        self._hide_trial_card()
        next_step, self._pending_next = self._pending_next, None
        if next_step is not None:
            next_step()

    def keyPressEvent(self, event):
        """Space/Enter also dismiss the result box (handy without the robot)."""
        if (self.dr_state == DiscreteReachState.SHOWING_RESULT
                and event.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter)):
            self._continue_after_result()
            return
        super().keyPressEvent(event)

    def transition_to_final_home(self):
        """Transition back to Home after the last peak target."""
        self.current_peak_index = len(self.peak_sequence) # Signal we are done with peaks
        self.reach_start_time = 0.0
        self.dr_state = DiscreteReachState.MOVING_TO_HOME
        self.canvas.discrete_reach_state = self.dr_state
        self.canvas.current_discrete_reach_target = DiscreteReachTarget.HOME
        self.canvas.instruction_text = "Return to Home for final hold."

    def auto_transition_after_hold(self):
        """Advance to next target in sequence."""
        self.current_peak_index += 1
        self.reach_start_time = 0.0
        self.dr_state = DiscreteReachState.MOVING_TO_HOME
        self.canvas.discrete_reach_state = self.dr_state
        self.canvas.current_discrete_reach_target = DiscreteReachTarget.HOME
        self.canvas.instruction_text = "Return to Home position."

    def handle_button_release(self):
        """Handle device button release for state machine transitions."""
        print(f"[DR] Button released in state: {self.dr_state}")

        if self.dr_state == DiscreteReachState.SHOWING_RESULT:
            self._continue_after_result()
            return

        if self.dr_state == DiscreteReachState.INACTIVE:
            # Start assessment
            super().handle_button_release()
            return

        if self.dr_state == DiscreteReachState.INIT:
            # Move to Home vertex to start sequence
            self.dr_state = DiscreteReachState.MOVING_TO_HOME
            self.canvas.current_discrete_reach_target = DiscreteReachTarget.HOME
            self.canvas.discrete_reach_state = self.dr_state
            self.canvas.instruction_text = "Move to Home position (bottom vertex)."
            self.stay_in_target_start_time = 0.0

    def handle_new_data(self):
        """Process new data from robot."""
        # Update canvas position
        super().handle_new_data()
        # Process state machine
        self.run_dr_state_machine()

        # Continuously log raw data
        if self.mars is not None and self.dr_data is not None and getattr(self, "dr_state", None) not in (DiscreteReachState.INACTIVE, DiscreteReachState.INIT, DiscreteReachState.ALL_DONE, DiscreteReachState.SHOWING_RESULT):
            _, y, z = self.mars.ep_pos_in_plane
            target = getattr(self.canvas, "current_discrete_reach_target", DiscreteReachTarget.NONE)
            
            # Track trial number per target
            if target != self.last_tracked_target and target != DiscreteReachTarget.NONE:
                self.target_trial_counts[target] += 1
                self.last_tracked_target = target
            
            target_pos = self.dr_data.target_positions.get(target)
            
            if target_pos and target != DiscreteReachTarget.NONE:
                target_screen_pos = self.canvas.robot_to_screen(target_pos[0], target_pos[1])
                
                # Append target name to state (e.g. MOVING_TO_TARGET -> MOVING_TO_RIGHT)
                state_str = self.dr_state.name
                if self.dr_state in (DiscreteReachState.MOVING_TO_TARGET, DiscreteReachState.IN_TARGET, 
                                    DiscreteReachState.HOLD_STABILIZING, DiscreteReachState.HOLDING, 
                                    DiscreteReachState.MOVING_TO_HOME, DiscreteReachState.IN_HOME,
                                    DiscreteReachState.TARGET_COMPLETE):
                    state_str = f"{state_str}_{target.name}"
                
                row_dict = self._get_current_raw_data_row(
                    y, z, 
                    game_target_x=target_screen_pos[0], 
                    game_target_y=target_screen_pos[1], 
                    end_point_target_y=target_pos[0], 
                    end_point_target_z=target_pos[1],
                    game_state=self.dr_state.value,
                    state_name=state_str
                )
                row_dict["Target"] = target.name
                row_dict["Trial_Number"] = self.target_trial_counts[target]
            else:
                row_dict = self._get_current_raw_data_row(
                    y, z, 
                    game_state=self.dr_state.value,
                    state_name=self.dr_state.name
                )
                row_dict["Target"] = target.name if target != DiscreteReachTarget.NONE else ""
                row_dict["Trial_Number"] = self.target_trial_counts.get(target, "")
            self.dr_data.add_raw_data_point(row_dict)
            self.dr_data.add_summary_point(row_dict)

    def _show_summary(self):
        """Replace the canvas with the result overview card."""
        self._hide_summary()
        self.summary_widget = DiscreteReachSummaryWidget(
            self.dr_data, self.canvas.current_arom,
            self.TARGET_TOLERANCE, self._get_display_target_name,
        )
        layout = self.centralWidget().layout()
        layout.insertWidget(layout.indexOf(self.canvas), self.summary_widget, 1)
        self.canvas.setVisible(False)

    def _hide_summary(self):
        """Remove the overview card (if shown) and bring the canvas back."""
        widget = getattr(self, "summary_widget", None)
        if widget is not None:
            self.centralWidget().layout().removeWidget(widget)
            widget.deleteLater()
            self.summary_widget = None
        self.canvas.setVisible(True)

    def redo_assessment(self):
        """Discard discrete-reach samples and return to the initial prompt."""
        self._hide_summary()
        self._hide_trial_card()
        self._pending_next = None
        mlap_arom = self.canvas.current_arom
        if mlap_arom is None:
            mlap_arom = MarsArom.find_latest_assessment(
                "MLAP", patient_id=self.patient_id, limb=self.limb
            )
        if mlap_arom is None:
            return

        self.dr_data = DiscreteReachData(
            self.patient_id, self.time_point, self.is_demo, self.limb
        )
        self.dr_data.initialize_from_mlap(mlap_arom)

        self.state = AromAssessState.INIT
        self.dr_state = DiscreteReachState.INACTIVE
        self.current_peak_index = 0
        self.peak_sequence = []
        self.holding_start_time = 0.0
        self.stay_in_target_start_time = 0.0
        self.reach_start_time = 0.0
        self.timed_out_targets = set()
        self.target_trial_counts = {t: 0 for t in DiscreteReachTarget}
        self.last_tracked_target = DiscreteReachTarget.NONE

        self.canvas.state = self.state
        self.canvas.current_arom = mlap_arom
        self.canvas.discrete_reach_targets = self.dr_data.target_positions
        self.canvas.discrete_reach_state = self.dr_state
        self.canvas.current_discrete_reach_target = DiscreteReachTarget.NONE
        self.canvas.completed_discrete_targets = set()
        self.canvas.dr_is_in_target = False
        self.canvas.dr_targets_total = 0
        self.canvas.dr_targets_remaining = 0
        self.canvas.countdown_timer = None
        self.canvas.instruction_text = "Discrete Reaching: Press robot button to begin"

        self.start_btn.setVisible(False)
        self.redo_btn.setVisible(False)
        self.save_btn.setVisible(False)
        print("Discrete reaching assessment reset for redo")

    def _get_display_target_name(self, target: DiscreteReachTarget) -> str:
        """Get the correctly mirrored target name for UI instructions."""
        name = target.name
        if self.canvas.limb_type == "RIGHT":
            if name == "LEFT":
                return "RIGHT"
            elif name == "RIGHT":
                return "LEFT"
        return name

    def save_and_close(self):
        """Save results and exit window."""
        if self.dr_data:
            filepath = self.dr_data.save_to_csv(session_subdir=self.session_subdir)
            print(f"Discrete Reaching assessment saved: {filepath}")
            # Emit completion signal
            self.assessment_finished.emit(self.movement_type)
        self.close()
