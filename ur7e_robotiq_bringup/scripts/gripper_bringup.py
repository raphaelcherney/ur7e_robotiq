#!/usr/bin/env python3
"""Bring up the real Robotiq gripper whenever the robot program (ros_control) starts.

On the real robot the gripper is reached through the UR wrist connector (Tool Comm Forwarder
URCapX). The robot only powers the tool and enables its RS-485 interface once the External
Control program has been played, so the gripper can't be activated at launch.

- The gripper hardware isn't started at launch (config/controller_manager_real_gripper.yaml):
  robotiq_driver checks that the gripper answers as soon as it opens its serial port.
- Each time the program starts, this node waits a moment, then starts the gripper hardware
  (first time only: robotiq_driver opens /tmp/ttyUR, which connects to the forwarder, and runs
  the activation stroke; re-activated once more if that activation looks incomplete) and any
  gripper controllers that aren't active.
- In headless mode, if that first start stops the robot program, the program is resent
  automatically (with the pendant workflow you press play again instead).
- It never switches anything off: the robot keeps the tool powered when the program stops, and
  ur_robot_driver's controller_stopper pauses the gripper controllers together with the arm's.
"""

import time

import rclpy
from controller_manager_msgs.srv import (
    ListControllers,
    ListHardwareComponents,
    SetHardwareComponentState,
    SwitchController,
)
from std_srvs.srv import Trigger
from lifecycle_msgs.msg import State
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import Bool

HARDWARE = "RobotiqGripperHardwareInterface"
CONTROLLERS = [
    "gripper_joint_state_broadcaster",
    "robotiq_gripper_controller",
    "robotiq_activation_controller",
]


class GripperBringup(Node):
    def __init__(self):
        super().__init__("gripper_bringup")
        self.delay = self.declare_parameter("activation_delay", 2.0).value
        # In headless mode there's no pendant program to press play on: if the gripper's
        # activation stops the robot program, send it again ourselves.
        self.headless = self.declare_parameter("headless_mode", False).value
        cm = "/controller_manager"
        self.list_hw = self.create_client(ListHardwareComponents, f"{cm}/list_hardware_components")
        self.set_hw = self.create_client(
            SetHardwareComponentState, f"{cm}/set_hardware_component_state"
        )
        self.list_ctrl = self.create_client(ListControllers, f"{cm}/list_controllers")
        self.switch = self.create_client(SwitchController, f"{cm}/switch_controller")
        self.reactivate = self.create_client(
            Trigger, "/robotiq_activation_controller/reactivate_gripper"
        )
        self.resend = self.create_client(Trigger, "/io_and_status_controller/resend_robot_program")
        self.resend_timer = None
        self.program_running = False
        self.needs_reactivation = False
        self.activation_start = 0.0
        self.timer = None
        qos = QoSProfile(
            depth=1,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        self.create_subscription(
            Bool, "/io_and_status_controller/robot_program_running", self.on_program, qos
        )
        self.get_logger().info("Waiting for the robot program (ros_control) to start...")

    def on_program(self, msg: Bool):
        self.program_running = msg.data
        if msg.data and self.timer is None:
            self.timer = self.create_timer(self.delay, self.bring_up)

    def bring_up(self):
        self.timer.cancel()
        self.destroy_timer(self.timer)
        self.timer = None
        if not self.program_running:
            return
        self.call(self.list_hw, ListHardwareComponents.Request(), self.after_list_hw)

    def after_list_hw(self, res):
        if res is None:
            return
        state = next((c.state.label for c in res.component if c.name == HARDWARE), None)
        if state == "active":
            self.activate_controllers()
            return
        self.get_logger().info("Robot program running: activating the gripper.")
        req = SetHardwareComponentState.Request()
        req.name = HARDWARE
        req.target_state = State(id=State.PRIMARY_STATE_ACTIVE, label="active")
        self.activation_start = time.monotonic()
        self.call(self.set_hw, req, self.after_set_hw)

    def after_set_hw(self, res):
        ok = res is not None and res.ok
        # A real activation stroke takes ~2 s. After the gripper has been powered off (e.g. robot
        # reboot), robotiq_driver's activation can instead "succeed" almost instantly without the
        # gripper really being activated; it then ignores commands. Only in that case, trigger
        # one explicit re-activation (fingers open/close).
        self.needs_reactivation = ok and time.monotonic() - self.activation_start < 0.5
        if self.headless and ok and self.resend_timer is None:
            # Starting the gripper hardware opens /tmp/ttyUR, which connects UR's serial bridge
            # to the Tool Comm Forwarder and stops the robot program. Restart it if that happened.
            self.resend_timer = self.create_timer(1.0, self.resend_if_stopped)
        if res is None or not res.ok:
            self.get_logger().error(
                "Could not activate the gripper. Check that the Tool Comm Forwarder URCapX is "
                "started and Tool I/O 'Controlled By' is 'User', then restart this launch "
                "(see README, Troubleshooting)."
            )
            return
        self.activate_controllers()

    def activate_controllers(self):
        self.call(self.list_ctrl, ListControllers.Request(), self.after_list_ctrl)

    def after_list_ctrl(self, res):
        if res is None:
            return
        inactive = [c.name for c in res.controller if c.name in CONTROLLERS and c.state != "active"]
        if not inactive:
            self.finish(changed=False)
            return
        req = SwitchController.Request()
        req.activate_controllers = inactive
        req.strictness = SwitchController.Request.BEST_EFFORT
        self.call(self.switch, req, self.after_switch)

    def after_switch(self, res):
        if res is not None and res.ok:
            self.finish(changed=True)
        else:
            self.get_logger().error("Could not activate the gripper controllers.")

    def resend_if_stopped(self):
        self.resend_timer.cancel()
        self.destroy_timer(self.resend_timer)
        self.resend_timer = None
        if self.program_running:
            return
        self.get_logger().info("Robot program stopped during gripper activation: resending it.")
        self.call(self.resend, Trigger.Request(), self.after_resend)

    def after_resend(self, res):
        if res is None or not res.success:
            self.get_logger().error(
                "Could not resend the robot program. Is the robot in Remote Control mode?"
            )

    def finish(self, changed):
        if self.needs_reactivation:
            self.needs_reactivation = False
            self.get_logger().info("Gripper activation looked incomplete: re-activating it.")
            self.call(self.reactivate, Trigger.Request(), self.after_reactivate)
        elif changed:
            self.get_logger().info("Gripper ready.")

    def after_reactivate(self, res):
        if res is not None and res.success:
            self.get_logger().info("Gripper ready.")
        else:
            self.get_logger().error("Gripper re-activation failed.")

    def call(self, client, req, callback):
        if not client.wait_for_service(timeout_sec=10.0):
            self.get_logger().error(f"Service {client.srv_name} not available.")
            callback(None)
            return
        client.call_async(req).add_done_callback(lambda f: callback(f.result()))


def main():
    rclpy.init()
    rclpy.spin(GripperBringup())


if __name__ == "__main__":
    main()
